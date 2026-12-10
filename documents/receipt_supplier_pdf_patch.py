from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path

from django.http import FileResponse
from rest_framework.views import APIView

from accounts.permissions import require
from common.jobs import enqueue, job_handler
from common.models import BackgroundJob
from documents.models import ReceiptImportJob
from documents.receipt_metadata import json_safe, receipt_verified_data
from documents.selectors import get_document_or_404

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AmountTarget:
    key: str
    old: Decimal
    new: Decimal | str
    aliases: tuple[str, ...]
    page_index: int | None = None
    page_markers: tuple[str, ...] = ()
    # Derived aggregate values (for example ``taxes`` when individual tax
    # rows are present) are useful when the supplier prints an aggregate too,
    # but their absence must not block safe updates of the real rows + total.
    required: bool = True


_FINANCIAL_FIELDS = (
    ("fare", ("ТАРИФ", "FARE")),
    ("publishedFare", (
        "ТАРИФ/FARE",
        "BASE FARE",
        "PUBLISHED FARE",
        "ТАРИФ",
        "FARE",
    )),
    ("equivalentFare", (
        "ЭКВИВ. ТАРИФА/EQUIVALENT FARE PAID",
        "ЭКВИВ. ТАРИФА",
        "EQUIVALENT FARE PAID",
        "EQUIVALENT FARE",
    )),
    ("taxes", (
        "ТАКСЫ ПЕРЕВОЗЧИКА",
        "СБОРЫ ПЕРЕВОЗЧИКА",
        "CARRIER TAXES",
        "CARRIER TAX",
        "СБОР/TAX",
        "TAXES",
        "TAX",
        "ТАКС",
    )),
    ("fees", ("СБОР АСБ", "СБОР СА", "SERVICE FEE", "FEE", "СБОР")),
    ("total", (
        "ВСЕГО К ОПЛАТЕ",
        "ИТОГО ПО ТАРИФУ/СБОРАМ",
        "СУММА ПЛАТЕЖА",
        "ИТОГО",
        "TOTAL",
        "PAYMENT AMOUNT",
        "AMOUNT",
    )),
    ("ticketCost", ("БИЛЕТ", "TICKET")),
    ("reservedSeatCost", ("ПЛАЦКАРТА", "RESERVED SEAT")),
    ("agencyServiceFee", ("СЕРВИСНЫЙ СБОР", "SERVICE FEE", "СБОР")),
    ("additionalFees", ("ДОПОЛНИТЕЛЬНЫЕ СБОРЫ", "ADDITIONAL", "СБОР")),
    ("supplierCost", (
        "СТОИМОСТЬ ПОСТАВЩИКА",
        "СТОИМОСТЬ ПРОЖИВАНИЯ",
        "СТОИМОСТЬ ТРАНСФЕРА",
        "СТОИМОСТЬ УСЛУГИ",
        "БАЗОВАЯ СТОИМОСТЬ",
        "SUPPLIER COST",
        "ACCOMMODATION COST",
        "ROOM RATE",
        "TRANSFER PRICE",
        "SERVICE PRICE",
    )),
    ("markup", ("НАДБАВКА", "НАЦЕНКА", "MARKUP")),
    ("discount", ("СКИДКА", "DISCOUNT")),
    ("commission", ("КОМИССИЯ", "COMMISSION")),
)
_BREAKDOWNS = (
    ("fareBreakdown", ("ТАРИФ", "FARE")),
    ("taxBreakdown", ("TAX", "ТАКС", "СБОР")),
    ("feeBreakdown", ("FEE", "СБОР")),
)
_GROUP_KEYS = ("groupTickets", "receiptItems", "receipt_items", "receipts", "railTickets")
_IT_PRICE_MODES = {"it", "itfare", "fareit", "закрыть как it", "closed_it"}
_IT_FARE_FIELDS = ("fare", "publishedFare", "equivalentFare")
# На IT закрывается только тариф. Итог, таксы, сборы и любые другие цифры
# бланка остаются как есть — их правит обычный финансовый пересчёт.
_IT_CLOSED_FIELDS = _IT_FARE_FIELDS
_FARE_CURRENCIES = ("RUB", "РУБ.", "РУБ", "EUR", "USD", "KGS", "KZT", "CNY", "₽", "$", "€")


def _alias_owner_length(context: str) -> int:
    """Длина самой точной подписи бланка, встреченной в строке.

    Подписи пересекаются как подстроки: «ТАРИФ» входит в «ЭКВИВ. ТАРИФА»,
    а «СБОР» — в «СБОР/TAX/FEE/CHARGE». Из-за этого правка одного поля
    переписывала соседнюю строку, которая менять не должна была, и на бланке
    оказывались две суммы одна поверх другой. Строку определяет самая длинная
    (то есть самая конкретная) подпись, которая в ней встретилась.
    """

    upper = context.upper()
    best = 0
    for _key, aliases in (*_FINANCIAL_FIELDS, *_BREAKDOWNS):
        for alias in aliases:
            if alias and alias.upper() in upper and len(alias) > best:
                best = len(alias)
    return best


def _target_owns_context(target, context: str) -> bool:
    """Можно ли править сумму в этой строке под подписью этого поля.

    Поле владеет строкой, если его собственная подпись и есть самая точная
    в ней. Поля-синонимы (`fare` и `publishedFare` — одна и та же графа
    «Тариф/Fare») друг друга не блокируют: у более конкретного поля набор
    подписей включает подписи общего.
    """

    if not target.aliases:
        return True
    upper = context.upper()
    own = max(
        (len(alias) for alias in target.aliases if alias and alias.upper() in upper),
        default=0,
    )
    if not own:
        return False
    owner = _alias_owner_length(context)
    if own >= owner:
        return True
    own_aliases = {alias.upper() for alias in target.aliases if alias}
    for _key, aliases in (*_FINANCIAL_FIELDS, *_BREAKDOWNS):
        upper_aliases = {alias.upper() for alias in aliases if alias}
        matched = max(
            (len(alias) for alias in aliases if alias and alias.upper() in upper),
            default=0,
        )
        # Владелец строки включает в себя это поле — значит графа та же.
        if matched == owner and own_aliases <= upper_aliases:
            return True
    return False


def _blocked_by_row_owner(target, text: str) -> bool:
    """Принадлежит ли этот кусок текста другой графе бланка.

    Проверяется только текст самого блока — одной строки бланка. Более широкий
    контекст охватывает несколько граф сразу, и правило «строкой владеет самая
    точная подпись» к нему неприменимо.
    """

    if not target.aliases or not text:
        return False
    if _alias_owner_length(text) == 0:
        # Подписи в строке нет — решать нечего, работает обычная проверка.
        return False
    return not _target_owns_context(target, text)


def _decimal(value) -> Decimal | None:
    if value in (None, ""):
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value).replace("\u00a0", " ").replace(" ", "").replace(",", "."))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _value(data: dict, key: str):
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", key).lower()
    return data.get(key, data.get(snake))


def _uses_it_fare(data: dict) -> bool:
    output = _value(data, "output")
    if not isinstance(output, dict):
        return False
    price_mode = str(output.get("priceMode") or output.get("price_mode") or "").strip().lower()
    return price_mode in _IT_PRICE_MODES


_IT_FARE_FIELDS_ORDER = ("publishedFare", "equivalentFare", "fare")


def _it_closed_fields(before: dict) -> list[tuple[str, bool]]:
    """Печатные представления тарифа, которые закрываются на IT.

    Бланк перевозчика печатает тариф дважды: опубликованный в валюте тарифа и
    эквивалент в валюте расчёта. Закрываются оба; остальные суммы бланка —
    итог, таксы, сборы — не трогаются.
    """

    order = _IT_FARE_FIELDS_ORDER
    fields: list[tuple[str, bool]] = []
    seen_amounts: set = set()
    for key in order:
        amount = _decimal(_value(before, key))
        if amount is None:
            continue
        # Повтор той же суммы отдельной целью не становится: стратегии правки
        # заменяют все вхождения числа, а вторая цель на ту же сумму делала
        # правку неприменимой целиком.
        if amount in seen_amounts:
            continue
        seen_amounts.add(amount)
        fields.append((key, True))
    return fields


def _it_fare_fields(before: dict) -> set[str]:
    """Совместимость: набор ключей тарифа, закрываемых на IT."""

    return {key for key, _ in _it_closed_fields(before) if key in _IT_FARE_FIELDS}


def _target_amount_pattern(variant: str, target) -> re.Pattern:
    """Match an IT fare together with its adjacent currency marker."""

    amount = re.escape(variant)
    if str(target.new).strip().upper() != "IT":
        return re.compile(r"(?<!\d)" + amount + r"(?!\d)")
    currency = "(?:" + "|".join(re.escape(value) for value in _FARE_CURRENCIES) + ")"
    return re.compile(
        rf"(?:{currency}\s*{amount}(?!\d)|(?<!\d){amount}\s*{currency}|(?<!\d){amount}(?!\d))",
        flags=re.IGNORECASE,
    )


def _target_replacement(template: str, target) -> str:
    if str(target.new).strip().upper() == "IT":
        return "IT"
    return _format_like(template, target.new)


def _target_source_variants(variant: str, target) -> list[tuple[str, str]]:
    """Encoded-stream candidates, longest currency-bearing forms first."""

    if str(target.new).strip().upper() != "IT":
        return [(variant, _format_like(variant, target.new))]
    candidates = []
    for currency in _FARE_CURRENCIES:
        candidates.extend((
            (f"{currency} {variant}", "IT"),
            (f"{currency}{variant}", "IT"),
            (f"{variant} {currency}", "IT"),
            (f"{variant}{currency}", "IT"),
        ))
    candidates.append((variant, "IT"))
    return candidates


def _row_identity(row: dict) -> str:
    """Stable identity for a fare/tax/fee row across editor reordering."""

    if not isinstance(row, dict):
        return ""
    code = str(row.get("code") or "").strip().casefold()
    label = str(row.get("label") or row.get("name") or "").strip().casefold()
    source = code or label
    return "".join(character for character in source if character.isalnum())


def _paired_breakdown_rows(old_rows, new_rows):
    """Pair financial rows by code/label and only then use safe position fallback.

    The editor may reorder tax rows after correcting recognition. Pairing with
    ``zip`` could then turn ``YR 100 -> XT 200`` into a false price edit. Known
    identities are never paired with a different known identity.
    """

    if not isinstance(old_rows, list) or not isinstance(new_rows, list):
        return []
    old_by_identity: dict[str, list[tuple[int, dict]]] = {}
    for index, row in enumerate(old_rows):
        if not isinstance(row, dict):
            continue
        identity = _row_identity(row)
        if identity:
            old_by_identity.setdefault(identity, []).append((index, row))

    used_old: set[int] = set()
    pairs: list[tuple[int, dict, dict]] = []
    unresolved_new: list[tuple[int, dict]] = []
    for new_index, new_row in enumerate(new_rows):
        if not isinstance(new_row, dict):
            continue
        identity = _row_identity(new_row)
        candidates = old_by_identity.get(identity, []) if identity else []
        match = next((item for item in candidates if item[0] not in used_old), None)
        if match is None:
            unresolved_new.append((new_index, new_row))
            continue
        old_index, old_row = match
        used_old.add(old_index)
        pairs.append((new_index, old_row, new_row))

    # Rows without an identity are still safely pairable by their unchanged
    # position. A known code/label is never paired with a different one.
    for new_index, new_row in unresolved_new:
        if new_index >= len(old_rows) or new_index in used_old:
            continue
        old_row = old_rows[new_index]
        if not isinstance(old_row, dict):
            continue
        if _row_identity(old_row) or _row_identity(new_row):
            continue
        used_old.add(new_index)
        pairs.append((new_index, old_row, new_row))
    return sorted(pairs, key=lambda item: item[0])


def _breakdown_changed(before: dict, after: dict, breakdown_key: str) -> bool:
    old_rows = _value(before, breakdown_key)
    new_rows = _value(after, breakdown_key)
    if not isinstance(old_rows, list) or not isinstance(new_rows, list) or not old_rows or not new_rows:
        return False
    if {_row_identity(row) for row in old_rows} != {_row_identity(row) for row in new_rows}:
        return True
    return any(
        _decimal(old_row.get("amount")) != _decimal(new_row.get("amount"))
        for _index, old_row, new_row in _paired_breakdown_rows(old_rows, new_rows)
    )


def _first_group(data: dict) -> list:
    for key in _GROUP_KEYS:
        value = data.get(key)
        if isinstance(value, list) and value:
            return value
    return []


def _source_financial_signature(data: dict) -> tuple:
    """Compare legacy snapshots with a fresh immutable-source extraction.

    Old records do not have a source checksum.  Some of those snapshots are
    valid but contain an editor-only singleton ``receipts`` wrapper; others
    were accidentally captured *after* a price edit.  Comparing the monetary
    content lets us keep the richer valid wrapper while rejecting a mutated
    baseline.  Multi-ticket documents are compared per ticket so an edit to
    only one passenger cannot be hidden by an unchanged parent aggregate.
    """

    if not isinstance(data, dict):
        return ()
    group = _first_group(data)
    scopes = group if len(group) > 1 else [data]
    financial_keys = tuple(key for key, _aliases in _FINANCIAL_FIELDS)

    def amount(value):
        parsed = _decimal(value)
        return str(parsed.normalize()) if parsed is not None else None

    def breakdown(scope: dict, key: str) -> tuple:
        rows = _value(scope, key)
        if not isinstance(rows, list):
            return ()
        return tuple(sorted(
            (_row_identity(row), amount(row.get("amount")))
            for row in rows
            if isinstance(row, dict)
        ))

    return tuple(
        (
            tuple(amount(_value(scope, key)) for key in financial_keys),
            tuple(breakdown(scope, key) for key, _aliases in _BREAKDOWNS),
        )
        for scope in scopes
        if isinstance(scope, dict)
    )


def _ticket_page_markers(data: dict) -> tuple[str, ...]:
    if not isinstance(data, dict):
        return ()
    values = (
        _value(data, "blankId"),
        _value(data, "ticketNo"),
        data.get("ticket_number"),
        _value(data, "docNo"),
        data.get("document_number"),
        data.get("passenger"),
        data.get("passenger_name"),
    )
    return tuple(dict.fromkeys(str(value).strip() for value in values if str(value or "").strip()))


def _page_marker_token(value) -> str:
    return "".join(character for character in str(value or "").casefold() if character.isalnum())


def _target_matches_page(
    target: AmountTarget,
    page_index: int,
    page,
    page_text_token: str | None = None,
) -> bool:
    """Match grouped tickets to the recognized physical source page.

    A single ticket can span several physical PDF pages. The editor's second
    blank is therefore not necessarily PDF page two (Aeroflot commonly uses
    pages 1–2 for ticket one and 3–4 for ticket two). Recognition records that
    physical page explicitly. Ticket/document markers remain the fallback for
    older payloads that do not contain a page number.
    """

    if target.page_index is not None:
        return target.page_index == page_index
    if target.page_markers:
        if page_text_token is None:
            try:
                page_text_token = _page_marker_token(page.extract_text() or "")
            except Exception:
                page_text_token = ""
        return any(
            marker and marker in page_text_token
            for marker in (_page_marker_token(value) for value in target.page_markers)
        )
    return True


def _collect_targets(
    before: dict,
    after: dict,
    *,
    page_index: int | None = None,
    prefix: str = "",
    page_markers: tuple[str, ...] = (),
) -> list[AmountTarget]:
    targets: list[AmountTarget] = []
    before = before if isinstance(before, dict) else {}
    after = after if isinstance(after, dict) else {}
    closes_fare_as_it = _uses_it_fare(after)
    it_closed_fields = dict(_it_closed_fields(before)) if closes_fare_as_it else {}
    aggregate_breakdowns = {
        "fare": "fareBreakdown",
        "taxes": "taxBreakdown",
        "fees": "feeBreakdown",
    }
    for key, aliases in _FINANCIAL_FIELDS:
        old = _decimal(_value(before, key))
        new = _decimal(_value(after, key))
        if closes_fare_as_it and key in _IT_CLOSED_FIELDS:
            if key in it_closed_fields and old is not None:
                targets.append(AmountTarget(
                    f"{prefix}{key}.it", old, "IT", aliases, page_index, page_markers,
                    it_closed_fields[key],
                ))
            continue
        if old is None or new is None or old == new:
            continue
        # A zero-valued component is usually absent from the supplier blank.
        # Replacing every printed zero is unsafe; the changed payable total is
        # still patched and reflects the new cost.
        if old == 0 and key != "total":
            continue
        # When individual rows changed, the top-level amount is a derived
        # aggregate. Patch it when the supplier actually prints it, but do not
        # reject an otherwise complete row + total correction when it does not.
        breakdown_key = aggregate_breakdowns.get(key)
        required = not (
            breakdown_key and _breakdown_changed(before, after, breakdown_key)
        )
        targets.append(AmountTarget(
            f"{prefix}{key}", old, new, aliases, page_index, page_markers, required
        ))
    for breakdown_key, fallback_aliases in _BREAKDOWNS:
        old_rows = _value(before, breakdown_key)
        new_rows = _value(after, breakdown_key)
        if not isinstance(old_rows, list) or not isinstance(new_rows, list):
            continue
        for index, old_row, new_row in _paired_breakdown_rows(old_rows, new_rows):
            old = _decimal(old_row.get("amount"))
            new = _decimal(new_row.get("amount"))
            if old is None or new is None or old == new:
                continue
            if old == 0:
                continue
            row_aliases = tuple(
                str(value).strip()
                for value in (old_row.get("code"), old_row.get("label"), new_row.get("code"), new_row.get("label"))
                if str(value or "").strip()
            )
            targets.append(AmountTarget(
                f"{prefix}{breakdown_key}[{index}]",
                old,
                new,
                row_aliases or fallback_aliases,
                page_index,
                page_markers,
            ))
    old_group = _first_group(before)
    new_group = _first_group(after)
    if old_group and new_group:
        for index, (old_child, new_child) in enumerate(
            zip(old_group, new_group, strict=False)
        ):
            if isinstance(old_child, dict) and isinstance(new_child, dict):
                targets.extend(_collect_targets(
                    old_child,
                    new_child,
                    page_index=index,
                    prefix=f"{prefix}receipt[{index}].",
                    page_markers=_ticket_page_markers(old_child) or _ticket_page_markers(new_child),
                ))
    deduped: dict[tuple, AmountTarget] = {}
    for target in targets:
        deduped[(target.key, target.old, target.new, target.page_index)] = target
    return list(deduped.values())


def _amount_variants(value: Decimal) -> list[str]:
    result: set[str] = set()
    absolute = abs(value)
    source_decimals = max(-absolute.as_tuple().exponent, 0)
    decimal_counts = {0, 2}
    if 0 < source_decimals <= 4:
        decimal_counts.add(source_decimals)
    for decimals in sorted(decimal_counts):
        if decimals == 0 and absolute != absolute.to_integral_value():
            continue
        rendered = f"{absolute:.{decimals}f}"
        whole, _, fraction = rendered.partition(".")
        grouped = f"{int(whole):,}".replace(",", " ")
        result.update((whole, grouped))
        if decimals:
            result.update((f"{whole}.{fraction}", f"{whole},{fraction}", f"{grouped}.{fraction}", f"{grouped},{fraction}"))
    if value < 0:
        result = {"-" + item for item in result}
    return sorted(result, key=len, reverse=True)


def _format_like(template: str, value: Decimal | str) -> str:
    if isinstance(value, str):
        return value
    normalized = template.replace("\u00a0", " ")
    sign = "-" if value < 0 else ""
    value = abs(value)
    decimal_match = re.search(r"([.,])(\d+)$", normalized)
    decimals = len(decimal_match.group(2)) if decimal_match else 0
    decimal_separator = decimal_match.group(1) if decimal_match else ""
    if decimals:
        raw = f"{value:.{decimals}f}"
        whole, fraction = raw.split(".")
    else:
        whole = str(int(value.to_integral_value()))
        fraction = ""
    integer_template = re.sub(r"[.,]\d+$", "", normalized).lstrip("-")
    if " " in integer_template:
        whole = f"{int(whole):,}".replace(",", " ")
    return sign + whole + (decimal_separator + fraction if decimals else "")


def _font_codec(font):
    try:
        from pypdf._cmap import build_char_map_from_dict
        _subtype, _space, encoding, char_map = build_char_map_from_dict(200, font)
    except Exception:
        return None
    if not isinstance(encoding, str) or not isinstance(char_map, dict):
        return None
    inverse = {
        unicode_char: encoded_char
        for encoded_char, unicode_char in char_map.items()
        if isinstance(encoded_char, str) and isinstance(unicode_char, str) and len(unicode_char) == 1
    }
    return encoding, char_map, inverse


def _original_bytes(value) -> bytes:
    raw = getattr(value, "original_bytes", None)
    if raw is not None:
        return bytes(raw)
    try:
        return bytes(value)
    except Exception:
        return str(value).encode("latin1", errors="ignore")


def _decode_text(value, codec) -> str:
    if codec is None:
        return str(value)
    encoding, char_map, _inverse = codec
    try:
        encoded_text = _original_bytes(value).decode(encoding)
    except Exception:
        return str(value)
    return "".join(char_map.get(char, char) for char in encoded_text)


def _encode_text(text: str, codec):
    from pypdf.generic import ByteStringObject
    if codec is None:
        return None
    encoding, _char_map, inverse = codec
    encoded_chars: list[str] = []
    for char in text:
        encoded = inverse.get(char)
        if encoded is None:
            if ord(char) < 128:
                encoded = char
            else:
                return None
        encoded_chars.append(encoded)
    try:
        return ByteStringObject("".join(encoded_chars).encode(encoding))
    except Exception:
        return None


def _replace_combined_text(array, codec, target: AmountTarget, context: str) -> int:
    from pypdf.generic import ByteStringObject, TextStringObject
    positions = [index for index, item in enumerate(array) if isinstance(item, (TextStringObject, ByteStringObject))]
    if not positions:
        return 0
    chunks = [_decode_text(array[index], codec) for index in positions]
    combined = "".join(chunks)
    upper_context = (context + " " + combined).upper()
    if target.aliases and not any(alias.upper() in upper_context for alias in target.aliases):
        return 0
    for variant in _amount_variants(target.old):
        match = _target_amount_pattern(variant, target).search(combined)
        if not match:
            continue
        replacement = _target_replacement(match.group(0), target)
        updated = combined[: match.start()] + replacement + combined[match.end() :]
        if len(updated) == len(combined):
            offset = 0
            for array_index, chunk in zip(positions, chunks, strict=True):
                replacement_chunk = updated[offset : offset + len(chunk)]
                offset += len(chunk)
                encoded = _encode_text(replacement_chunk, codec)
                if encoded is None:
                    return 0
                array[array_index] = encoded
            return 1
        char_cursor = 0
        first_pos = last_pos = None
        prefix = suffix = ""
        for position_index, chunk in enumerate(chunks):
            start = char_cursor
            end = start + len(chunk)
            if first_pos is None and match.start() < end:
                first_pos = position_index
                prefix = chunk[: max(0, match.start() - start)]
            if match.end() <= end and last_pos is None:
                last_pos = position_index
                suffix = chunk[max(0, match.end() - start) :]
                break
            char_cursor = end
        if first_pos is None:
            continue
        if last_pos is None:
            last_pos = len(chunks) - 1
        new_first = prefix + replacement + (suffix if first_pos == last_pos else "")
        encoded = _encode_text(new_first, codec)
        if encoded is None:
            return 0
        array[positions[first_pos]] = encoded
        for position_index in range(first_pos + 1, last_pos + 1):
            if position_index == last_pos and first_pos != last_pos and suffix:
                tail = _encode_text(suffix, codec)
                if tail is None:
                    return 0
                array[positions[position_index]] = tail
            else:
                array[positions[position_index]] = ByteStringObject(b"")
        return 1
    return 0



def patch_supplier_pdf(content: bytes, before: dict, after: dict) -> tuple[bytes | None, dict]:
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import ArrayObject, ByteStringObject, ContentStream, TextStringObject
    targets = _collect_targets(before, after)
    closes_fare_as_it = _uses_it_fare(after)
    report = {"requested": len(targets), "applied": 0, "unapplied": [], "font_preserved": True, "source_immutable": True}
    if not targets:
        return None, report
    reader = PdfReader(BytesIO(content))
    applied_keys: set[str] = set()
    for page_index, page in enumerate(reader.pages):
        resources = page.get("/Resources") or {}
        font_resources = resources.get("/Font") or {}
        codecs = {str(name): _font_codec(reference.get_object()) for name, reference in font_resources.items()}
        stream = ContentStream(page.get_contents(), reader)
        active_font = None
        recent_text: list[str] = []
        page_changed = False
        for operands, operator in stream.operations:
            if operator == b"Tf" and operands:
                active_font = str(operands[0])
                continue
            codec = codecs.get(active_font)
            if operator == b"TJ" and operands and isinstance(operands[0], ArrayObject):
                array = operands[0]
                visible = "".join(_decode_text(item, codec) for item in array if isinstance(item, (TextStringObject, ByteStringObject)))
                context = " ".join(recent_text[-12:])
                for target in targets:
                    if target.key in applied_keys or not _target_matches_page(target, page_index, page):
                        continue
                    if _replace_combined_text(array, codec, target, context):
                        applied_keys.add(target.key)
                        report["applied"] += 1
                        page_changed = True
                        visible = "".join(_decode_text(item, codec) for item in array if isinstance(item, (TextStringObject, ByteStringObject)))
                if visible:
                    recent_text.append(visible)
            elif operator in (b"Tj", b"'", b'"') and operands:
                item = operands[-1]
                if not isinstance(item, (TextStringObject, ByteStringObject)):
                    continue
                visible = _decode_text(item, codec)
                context = " ".join(recent_text[-12:]) + " " + visible
                updated = visible
                changed_targets: list[str] = []
                for target in targets:
                    if target.key in applied_keys or not _target_matches_page(target, page_index, page):
                        continue
                    if target.aliases and not any(alias.upper() in context.upper() for alias in target.aliases):
                        continue
                    for variant in _amount_variants(target.old):
                        match = _target_amount_pattern(variant, target).search(updated)
                        if match:
                            replacement = _target_replacement(match.group(0), target)
                            updated = updated[: match.start()] + replacement + updated[match.end() :]
                            changed_targets.append(target.key)
                            break
                if changed_targets:
                    encoded = _encode_text(updated, codec)
                    if encoded is not None:
                        operands[-1] = encoded
                        page_changed = True
                        for key in changed_targets:
                            applied_keys.add(key)
                            report["applied"] += 1
                if updated:
                    recent_text.append(updated)
        if page_changed:
            page.replace_contents(stream)
    missing = [target for target in targets if target.key not in applied_keys]
    report["unapplied"] = [target.key for target in missing if target.required]
    report["optional_unapplied"] = [target.key for target in missing if not target.required]
    report["required"] = sum(1 for target in targets if target.required)
    if report["unapplied"]:
        return None, report
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    output = BytesIO()
    writer.write(output)
    corrected = output.getvalue()
    if closes_fare_as_it:
        leaks = _detect_it_leaks(corrected, _it_closed_amounts(targets))
        report["it_leaks"] = leaks
        if leaks:
            # Закрытый тариф не должен утечь в клиентский документ ни одной
            # цифрой: лучше отдать бланк на ручную проверку, чем опубликовать
            # PDF, из которого цена восстанавливается вычитанием.
            return None, report
    return corrected, report


def _draft_base_verified(draft, parser_status: str) -> dict:
    if draft is None:
        return {}
    raw_extraction = getattr(getattr(draft, "import_job", None), "raw_extraction", None)
    return receipt_verified_data({
        **(raw_extraction if isinstance(raw_extraction, dict) else {}),
        "issuer": draft.issuer,
        "passenger_name": draft.passenger_name,
        "segments": draft.segments,
        "fare": str(draft.fare) if draft.fare is not None else None,
        "taxes": str(draft.taxes) if draft.taxes is not None else None,
        "fees": str(draft.fees) if draft.fees is not None else None,
        "total": str(draft.total) if draft.total is not None else None,
        "currency": draft.currency,
        "fare_breakdown": draft.fare_breakdown,
        "tax_breakdown": draft.tax_breakdown,
        "fee_breakdown": draft.fee_breakdown,
        "receipt_items": draft.receipt_items,
    }, parser_status=parser_status)


def _base_verified_from_document(document) -> dict:
    metadata = document.metadata or {}
    supplier = metadata.get("supplier_original") or {}
    cached = supplier.get("base_verified_data")
    original = document.versions.filter(mime_type="application/pdf").order_by("version").first()
    source_checksum = str(getattr(original, "checksum_sha256", "") or "")
    cached_checksum = str(supplier.get("base_source_checksum_sha256") or "")
    # Only trust a cached baseline when it is explicitly tied to the immutable
    # source PDF. Legacy documents may have a `base_verified_data` value that
    # was first populated after an editor update; treating that mutable value
    # as the supplier source makes every edit compare equal and yields
    # requested=0. Re-extract v1 once and stamp its checksum to self-heal those
    # documents without a data migration.
    if (
        isinstance(cached, dict)
        and cached
        and original is not None
        and source_checksum
        and cached_checksum == source_checksum
    ):
        return cached

    if original is not None and original.file:
        try:
            from documents.services import extract_receipt_fields

            with original.file.open("rb") as source:
                extraction = extract_receipt_fields(
                    source.read(),
                    mime=original.mime_type,
                    name=original.original_name or document.title,
                )
            verified = receipt_verified_data(
                extraction.get("fields") or {},
                parser_status=extraction.get("status") or "parsed",
            )
            if verified:
                # Preserve a financially identical legacy snapshot because it
                # can contain editor compatibility structure (notably a
                # singleton receipts wrapper) absent from a fresh parser run.
                # A financially different cache is the broken mutable
                # baseline responsible for requested=0 and must be replaced.
                if (
                    isinstance(cached, dict)
                    and cached
                    and _source_financial_signature(cached)
                    == _source_financial_signature(verified)
                ):
                    logger.info(
                        "supplier_pdf_base_validated document_id=%s source_version=%s "
                        "source_checksum=%s",
                        document.id,
                        original.version,
                        source_checksum,
                    )
                    return cached
                logger.info(
                    "supplier_pdf_base_rebuilt document_id=%s source_version=%s source_checksum=%s",
                    document.id,
                    original.version,
                    source_checksum,
                )
                return verified
        except Exception:
            logger.exception(
                "supplier_pdf_base_rebuild_failed document_id=%s source_version=%s",
                document.id,
                original.version,
            )

    # A checksum-less cached snapshot remains a better fallback than no
    # financial source at all when the immutable PDF cannot be parsed.
    if isinstance(cached, dict) and cached:
        return cached
    receipt_import = metadata.get("receipt_import") or {}
    import_id = receipt_import.get("import_id")
    import_job = None
    if import_id:
        import_job = (
            ReceiptImportJob.objects.select_related("draft")
            .filter(pk=import_id, tenant_id=document.tenant_id)
            .first()
        )
    if import_job is None:
        import_job = (
            ReceiptImportJob.objects.select_related("draft")
            .filter(file_version__document_id=document.id, tenant_id=document.tenant_id)
            .order_by("created_at")
            .first()
        )
    draft = getattr(import_job, "draft", None) if import_job else None
    if draft is not None:
        verified = _draft_base_verified(draft, import_job.parser_status)
        if verified:
            return verified
    if original is None:
        return {}
    return {}


def _confirmed_verified_data(document, submitted: dict, parser_status: str) -> dict:
    """Use the financial values actually accepted by the confirm endpoint.

    The import UI stores pricing edits separately from the parsed receipt.  Its
    confirm request therefore contains the new fee/total in the top-level
    payload while ``supplier_original.verified_data`` can still contain the
    recognized source amounts.  ``ReceiptImportConfirmView`` persists the
    accepted values in ``receipt_import.corrected_fields``; those values must
    win when producing the corrected supplier PDF.
    """

    receipt_import = (document.metadata or {}).get("receipt_import") or {}
    confirmed = receipt_import.get("corrected_fields") or {}
    source = {
        **(submitted if isinstance(submitted, dict) else {}),
        **(confirmed if isinstance(confirmed, dict) else {}),
    }
    client_total = receipt_import.get("client_total")
    if client_total not in (None, ""):
        # The accepted supplier components intentionally exclude the agency
        # markup.  The payable amount printed in the corrected working PDF is
        # the client total, while fare/taxes/fees stay available separately.
        source["total"] = client_total
    return receipt_verified_data(source, parser_status=parser_status)


def _sync_supplier_pdf(document, base_verified: dict, corrected_verified: dict, user) -> dict:
    metadata = document.metadata or {}
    supplier = {**(metadata.get("supplier_original") or {})}
    original = document.versions.filter(mime_type="application/pdf").order_by("version").first()
    if base_verified:
        # The value returned by `_base_verified_from_document` is either tied
        # to this immutable source checksum or rebuilt directly from v1. Always
        # replace a legacy/unverified cache so one successful retry repairs the
        # document permanently.
        supplier["base_verified_data"] = json_safe(base_verified)
        if original is not None and original.checksum_sha256:
            supplier["base_source_checksum_sha256"] = original.checksum_sha256
            supplier["base_source_version"] = original.version
    result = {"status": "source", "source_version": original.version if original else None, "corrected_version": None, "requested": 0, "applied": 0, "font_preserved": True}
    if original is None or not base_verified or not original.file:
        result["status"] = "unsupported"
    else:
        try:
            with original.file.open("rb") as source:
                corrected_content, patch_report = patch_supplier_pdf(source.read(), base_verified, corrected_verified)
        except (FileNotFoundError, OSError, ValueError) as error:
            logger.warning(
                "supplier_pdf_source_open_failed document_id=%s version=%s error=%s",
                document.id,
                original.version,
                error,
            )
            corrected_content, patch_report = None, {"requested": 0, "applied": 0, "font_preserved": True}
        result.update(patch_report)
        if patch_report["requested"] == 0:
            receipt_import = {**(metadata.get("receipt_import") or {})}
            receipt_import.pop("supplier_corrected_version", None)
            metadata = {**metadata, "supplier_original": supplier, "receipt_import": receipt_import}
        elif corrected_content is None:
            result["status"] = "manual_required"
            metadata = {**metadata, "supplier_original": supplier}
        else:
            from documents.services import add_document_version
            original_name = original.original_name or document.title or "supplier.pdf"
            version = add_document_version(
                document,
                content=corrected_content,
                mime="application/pdf",
                name=f"{Path(original_name).stem}-corrected.pdf",
                user=user,
                origin="supplier_fix",
                correction_reason="Финансовые корректировки перенесены в копию оригинала поставщика",
                correction_diff=json_safe(patch_report),
            )
            result.update({"status": "corrected", "corrected_version": version.version})
            receipt_import = {**(document.metadata or {}).get("receipt_import", {}), "supplier_corrected_version": version.version}
            metadata = {**(document.metadata or {}), "supplier_original": supplier, "receipt_import": receipt_import}
    metadata = {**metadata, "supplier_pdf_correction": json_safe(result)}
    document.metadata = metadata
    document.save(update_fields=["metadata"])
    logger.info(
        "supplier_pdf_sync document_id=%s status=%s requested=%s applied=%s "
        "strategy=%s source_version=%s corrected_version=%s",
        document.id,
        result.get("status"),
        result.get("requested", 0),
        result.get("applied", 0),
        result.get("strategy", ""),
        result.get("source_version"),
        result.get("corrected_version"),
    )
    return result


SUPPLIER_PDF_SYNC_JOB = "documents.supplier_pdf.sync"


def _request_financial_snapshot(stored: dict, submitted: dict, parser_status: str) -> dict:
    """Overlay exact editor amounts on the canonical saved receipt shape.

    Ticket-level compatibility code supplies stable page/ticket markers in the
    saved metadata. The request supplies the newest prices. Keeping the saved
    structure while copying only financial values avoids both stale grouped
    totals and legacy one-ticket wrappers that point the patcher at the wrong
    PDF scope.
    """

    canonical = json_safe(stored if isinstance(stored, dict) else {})
    current = receipt_verified_data(submitted, parser_status=parser_status)
    if not isinstance(canonical, dict) or not canonical:
        return current

    def overlay(target: dict, source: dict) -> dict:
        merged = {**target}
        for key, _aliases in _FINANCIAL_FIELDS:
            snake = re.sub(r"(?<!^)(?=[A-Z])", "_", key).lower()
            if key in source:
                merged[key] = source[key]
            if snake in source:
                merged[snake] = source[snake]
        for key, _aliases in _BREAKDOWNS:
            snake = re.sub(r"(?<!^)(?=[A-Z])", "_", key).lower()
            if key in source:
                merged[key] = source[key]
            if snake in source:
                merged[snake] = source[snake]
        if isinstance(source.get("output"), dict):
            # IT is a display correction, not a monetary edit.  Dropping this
            # object from the queued snapshot made the PDF worker see ordinary
            # numeric fare mode even though the editor already showed IT.
            merged["output"] = source["output"]
        return merged

    corrected = overlay(canonical, current)
    submitted_group = _first_group(current)
    stored_group = _first_group(canonical)
    parent_output = current.get("output") if isinstance(current.get("output"), dict) else None
    if len(submitted_group) > 1:
        merged_group = []
        for index, submitted_child in enumerate(submitted_group):
            stored_child = stored_group[index] if index < len(stored_group) else {}
            merged_child = overlay(
                stored_child if isinstance(stored_child, dict) else {},
                submitted_child if isinstance(submitted_child, dict) else {},
            )
            if parent_output and not isinstance(submitted_child.get("output"), dict):
                merged_child["output"] = parent_output
            merged_group.append(merged_child)
        for key in _GROUP_KEYS:
            corrected[key] = merged_group
        corrected["receiptCount"] = len(merged_group)
        corrected["receipt_count"] = len(merged_group)
    return corrected


def _enqueue_supplier_pdf_sync(document, request) -> BackgroundJob:
    """Keep at most one queued follow-up behind a currently running PDF job.

    Every job reads the latest verified document metadata, so reusing a queued
    job coalesces rapid editor changes without losing the final state.
    """

    metadata = document.metadata or {}
    supplier_original = metadata.get("supplier_original") or {}
    receipt_import = metadata.get("receipt_import") or {}
    submitted = request.data.get("verified_data") if hasattr(request.data, "get") else None
    # The request body is the only unambiguous snapshot of the values visible
    # in the editor. Metadata is also updated by ticket-level compatibility
    # wrappers and can briefly contain a previous group aggregate. Capturing
    # that older value made a real edit arrive at the patcher as requested=0.
    stored_snapshot = (
        supplier_original.get("verified_data")
        or receipt_import.get("verified_data")
        or {}
    )
    corrected_snapshot = (
        _request_financial_snapshot(
            stored_snapshot,
            submitted,
            "manual_review" if request.data.get("draft") else "parsed",
        )
        if isinstance(submitted, dict)
        else stored_snapshot
    )
    payload = {
        "document_id": str(document.id),
        # A later editor request can update document metadata while this job is
        # waiting. Keep the verified prices that caused this exact PDF sync so
        # an unrelated/stale request cannot turn a real edit into requested=0.
        "corrected_verified": json_safe(corrected_snapshot),
        "financial_edit": bool(request.data.get("pdf_financial_edit")),
    }
    queued = BackgroundJob.objects.filter(
        tenant_id=document.tenant_id,
        kind=SUPPLIER_PDF_SYNC_JOB,
        status=BackgroundJob.Status.QUEUED,
        payload__document_id=str(document.id),
    ).order_by("created_at").first()
    if queued is not None:
        queued.payload = payload
        queued.save(update_fields=["payload"])
        return queued
    return enqueue(
        SUPPLIER_PDF_SYNC_JOB,
        payload,
        priority=40,
        request=request,
        tenant_id=document.tenant_id,
    )


@job_handler(SUPPLIER_PDF_SYNC_JOB, max_attempts=3, retryable=True, user_cancellable=False)
def sync_supplier_pdf_job(job: BackgroundJob) -> dict:
    from documents.models import Document

    document_id = job.payload.get("document_id")
    document = Document.objects.filter(pk=document_id, tenant_id=job.tenant_id).first()
    if document is None:
        return {"status": "missing", "document_id": str(document_id or "")}
    metadata = document.metadata or {}
    supplier_original = metadata.get("supplier_original") or {}
    receipt_import = metadata.get("receipt_import") or {}
    corrected = (
        job.payload.get("corrected_verified")
        or supplier_original.get("verified_data")
        or receipt_import.get("verified_data")
        or {}
    )
    corrected_group = []
    if isinstance(corrected, dict):
        corrected_group = next(
            (
                rows
                for key in ("groupTickets", "receiptItems", "receipt_items", "receipts", "railTickets")
                if isinstance((rows := corrected.get(key)), list) and rows
            ),
            [],
        )
    logger.info(
        "supplier_pdf_job_input document_id=%s financial_edit=%s total=%s "
        "group_count=%s group_totals=%s",
        document.id,
        bool(job.payload.get("financial_edit")),
        corrected.get("total") if isinstance(corrected, dict) else None,
        len(corrected_group),
        [row.get("total") for row in corrected_group if isinstance(row, dict)],
    )
    base_verified = _base_verified_from_document(document)
    result = _sync_supplier_pdf(
        document,
        base_verified,
        corrected if isinstance(corrected, dict) else {},
        job.initiated_by or document.updated_by or document.created_by,
    )
    return {**result, "document_id": str(document.id)}


def install_receipt_supplier_pdf_patch() -> None:
    from documents import views
    if getattr(views.DocumentReceiptUpdateView.post, "_supplier_pdf_patch", False):
        return
    original_update = views.DocumentReceiptUpdateView.post
    original_confirm = views.ReceiptImportConfirmView.post

    def update_post(self, request, document_id):
        if request.data.get("preview_sync"):
            response = original_update(self, request, document_id)
            document = get_document_or_404(request.user, document_id)
            job = _enqueue_supplier_pdf_sync(document, request)
            try:
                from documents.serializers import DocumentSerializer

                response.data = DocumentSerializer(document).data
                response.data["supplier_pdf_correction"] = (
                    job.result
                    if job.status == BackgroundJob.Status.SUCCEEDED and isinstance(job.result, dict)
                    else {"status": "queued", "job_id": str(job.id)}
                )
            except Exception:
                pass
            return response
        document_before = get_document_or_404(request.user, document_id)
        base_verified = _base_verified_from_document(document_before)
        response = original_update(self, request, document_id)
        document = get_document_or_404(request.user, document_id)
        verified_input = request.data.get("verified_data")
        if isinstance(verified_input, dict):
            corrected = receipt_verified_data(verified_input, parser_status="manual_review" if request.data.get("draft") else "parsed")
            result = _sync_supplier_pdf(document, base_verified, corrected, request.user)
            try:
                from documents.serializers import DocumentSerializer
                response.data = DocumentSerializer(document).data
                response.data["supplier_pdf_correction"] = result
            except Exception:
                pass
        return response

    update_post._supplier_pdf_patch = True
    views.DocumentReceiptUpdateView.post = update_post

    def confirm_post(self, request, import_id):
        import_job = ReceiptImportJob.objects.filter(pk=import_id, tenant_id=request.user.tenant_id).first()
        draft = getattr(import_job, "draft", None) if import_job else None
        base_verified = _draft_base_verified(draft, import_job.parser_status if import_job else "parsed")
        response = original_confirm(self, request, import_id)
        document_id = response.data.get("document_id") if isinstance(response.data, dict) else None
        submitted_supplier = request.data.get("supplier_original")
        corrected_input = submitted_supplier.get("verified_data") if isinstance(submitted_supplier, dict) else None
        if document_id and isinstance(corrected_input, dict):
            document = get_document_or_404(request.user, document_id)
            corrected = _confirmed_verified_data(
                document,
                corrected_input,
                import_job.parser_status if import_job else "parsed",
            )
            result = _sync_supplier_pdf(document, base_verified, corrected, request.user)
            response.data["supplier_pdf_correction"] = result
        return response

    confirm_post._supplier_pdf_patch = True
    views.ReceiptImportConfirmView.post = confirm_post

    class DocumentSupplierPdfView(APIView):
        permission_classes = [require("documents.view")]

        def get(self, request, document_id):
            document = get_document_or_404(request.user, document_id)
            versions = document.versions.filter(mime_type="application/pdf").order_by("version")
            source = versions.first()
            if source is None:
                from common.errors import ApiError
                raise ApiError(code="NO_PDF_VERSION", message="PDF поставщика не найден", status_code=404)
            version = source
            corrected = (document.metadata or {}).get("receipt_import", {}).get("supplier_corrected_version")
            if not request.query_params.get("source") and corrected:
                candidate = versions.filter(version=corrected).first()
                if candidate is not None:
                    version = candidate
            if not version.file:
                from common.errors import ApiError
                raise ApiError(code="FILE_NOT_FOUND", message="Файл не найден на сервере", status_code=404)
            try:
                file_handle = version.file.open("rb")
            except (FileNotFoundError, OSError, ValueError):
                from common.errors import ApiError
                raise ApiError(code="FILE_NOT_FOUND", message="Файл не найден на сервере", status_code=404) from None
            response = FileResponse(file_handle, content_type="application/pdf")
            disposition = "attachment" if request.query_params.get("disposition") == "attachment" else "inline"
            response["Content-Disposition"] = f'{disposition}; filename="{version.original_name or document.title}"'
            response["X-Content-Type-Options"] = "nosniff"
            response["X-Frame-Options"] = "SAMEORIGIN"
            # Рабочая копия пересобирается при каждой правке стоимости и при
            # закрытии тарифа на IT, а адрес у неё один и тот же. Без запрета
            # кеширования браузер показывал бы прежний файл, и правка выглядела
            # бы непримененной.
            response["Cache-Control"] = "private, no-store, max-age=0"
            response["X-Supplier-PDF-Mode"] = "source" if version.version == source.version else "corrected"
            response["X-Supplier-Source-Version"] = str(source.version)
            response["X-Supplier-Display-Version"] = str(version.version)
            response["X-Supplier-Correction-Status"] = str(
                (document.metadata or {}).get("supplier_pdf_correction", {}).get("status") or "source"
            )
            return response

    views.DocumentSupplierPdfView = DocumentSupplierPdfView
