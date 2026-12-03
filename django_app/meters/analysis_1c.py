"""
Отчёт «Анализ 1С и базы»: количество приборов по типам и категориям в разрезе РЭС/ЭС
по выгрузке из 1c_reports и сравнение с нашей базой.

Только чтение: ни файлы, ни база не меняются.
"""
import os
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

import pandas as pd

from .management.commands.sync_1c_statuses import map_category, norm_serial
from .models import Device, Region
from .region_mapping import canonical_1c_name, check_folder, display_name, is_mapped

NO_TYPE = 'Не указан'
NO_CATEGORY = 'Не указана'
CATEGORY_LABELS = dict(Device.CATEGORY_CHOICES)
CATEGORY_ORDER = [label for _code, label in Device.CATEGORY_CHOICES] + [NO_CATEGORY]

STATUS_CHOICES = [('active', 'Только активные'), ('all', 'Все статусы')]
STATUS_LABELS = dict(Device.STATUS_CHOICES)

# Списки счётчиков по расхождениям: значение фильтра -> название
DIFF_KINDS = [
    ('only_1c', 'Только в 1С'),
    ('only_db', 'Только в базе'),
    ('not_active', 'В базе не активны'),
    ('region_diff', 'Другой район'),
    ('category_diff', 'Другая категория'),
]
# 'diff' - всё, из чего складывается разница количеств
DIFF_FILTERS = [('diff', 'Только в 1С и только в базе')] + DIFF_KINDS

# Кириллические буквы, которые в названиях типов набирают вместо латинских («СЕ-308»)
_TO_LATIN = str.maketrans('АВСЕНКМОРТХ', 'ABCEHKMOPTX')
_TO_CYRILLIC = str.maketrans('ABCEHKMOPTX', 'АВСЕНКМОРТХ')


def type_family(name):
    """
    Единое название типа ПУ для сравнения 1С и базы. В 1С и в базе один тип пишут по-разному
    («СЕ-308» / «CE308-S34.746», «ST-12» / «ST12-HW06», «DTZY217» / «DTZY-217 CT»), а исполнения
    CT и KUK 1С не различает, поэтому они объединяются.
    """
    s = str(name or '').upper().translate(_TO_LATIN)
    s = re.sub(r'\s+', '', s)
    if not s or s == 'NAN':
        return NO_TYPE
    s = re.sub(r'380B$', '', s)
    s = s.replace('KUK', '').replace('-', '').replace('"', '').replace(',', '.')
    s = re.sub(r'CT(/VT)?$', '', s)
    s = s.replace('P12SO1', 'P12S01')
    match = re.match(r'(CE\d{3}|ST12|ST34|ST3C)', s)
    if match:
        return match.group(1)
    # русское название («СЭТ4ТМ», «Гамма»): всё кириллицей, чтобы не смешивать алфавиты
    if re.search('[А-ЯЁ]', s):
        s = s.translate(_TO_CYRILLIC)
    return s or NO_TYPE


def available_folders(base_path, limit=15):
    """Папки выгрузок, новые первыми: [(имя, полная ли выгрузка)]."""
    if not os.path.isdir(base_path):
        return []
    names = sorted((n for n in os.listdir(base_path)
                    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', n) and os.path.isdir(os.path.join(base_path, n))),
                   reverse=True)[:limit]
    db_names = list(Region.objects.values_list('name', flat=True))
    return [(name, check_folder(base_path, name, db_names)[0]) for name in names]


def folder_signature(path):
    """Меняется, когда в папке изменили файлы (ключ кэша)."""
    parts = []
    for name in sorted(os.listdir(path)):
        if name.lower().endswith('.xlsx') and not name.startswith('~$'):
            stat = os.stat(os.path.join(path, name))
            parts.append(f'{name}:{stat.st_size}:{int(stat.st_mtime)}')
    return '|'.join(parts)


def _cell(value):
    return '' if value is None or pd.isna(value) else str(value).strip()


def read_1c_folder(path):
    """
    Читает выгрузку. Возвращает (records, duplicates, errors):
    records = {номер без ведущих нулей: (район, номер как в 1С, тип, категория, лицевой счёт)} - повторный номер
    считается один раз. Строки без номера (итоги «Количество ПУ» и т. п.) пропускаются.
    """
    records, duplicates, errors = {}, 0, []
    for filename in sorted(os.listdir(path)):
        if not filename.lower().endswith('.xlsx') or filename.startswith('~$'):
            continue
        name = filename[:-5].strip()
        if not is_mapped(name):
            errors.append(f'{filename}: района нет в маппинге, файл пропущен')
            continue
        district = display_name(canonical_1c_name(name))
        try:
            df = pd.read_excel(os.path.join(path, filename), engine='calamine', dtype=str)
            columns = {str(c).strip().lower(): c for c in df.columns}
            col_serial = next((c for low, c in columns.items() if 'завод' in low), None)
            col_type = next((c for low, c in columns.items() if 'счетчик' in low or 'тип пу' in low), None)
            col_category = next((c for low, c in columns.items() if 'категория' in low), None)
            col_account = next((c for low, c in columns.items() if 'лицев' in low), None)
            if col_serial is None or col_type is None or col_category is None:
                errors.append(f'{filename}: нет колонок «заводской №», «счетчик» или «Категория»')
                continue
            accounts = df[col_account] if col_account is not None else [None] * len(df)
            for serial, model, category, account in zip(df[col_serial], df[col_type], df[col_category], accounts):
                raw = _cell(serial)
                if not raw or 'количество' in raw.lower():
                    continue
                norm = norm_serial(raw)
                if norm == '0':
                    continue
                if norm in records:
                    duplicates += 1
                    continue
                records[norm] = (district, raw, _cell(model), _cell(category), _cell(account))
        except Exception as e:
            errors.append(f'{filename}: {e}')
    return records, duplicates, errors


def load_db_devices():
    """[(id, номер, тип, код категории, район, статус)] по всем приборам базы."""
    return list(Device.objects.values_list(
        'id', 'serial_number', 'model__model_name', 'category', 'region__name', 'status'))


def build_report(records, db_rows, status='active'):
    """
    Сравнение выгрузки 1С с базой. `status` ('active' или 'all') - какие приборы базы считаются
    в количествах и в «только в базе»; поиск номера из 1С идёт по всем приборам.
    """
    by_raw, by_norm, by_last8 = {}, defaultdict(list), defaultdict(list)
    for row in db_rows:
        raw = str(row[1]).strip()
        by_raw[raw] = row
        norm = norm_serial(raw)
        by_norm[norm].append(row)
        if len(norm) >= 8:
            by_last8[norm[-8:]].append(row)

    cat = {'c1': Counter(), 'db': Counter()}      # (район, категория) -> количество
    types = {'c1': Counter(), 'db': Counter()}    # (район, семейство типа) -> количество
    variants = defaultdict(lambda: {'c1': Counter(), 'db': Counter()})
    match = defaultdict(Counter)                  # район -> показатели сверки по номерам
    matched_ids = set()
    details = []                                  # счётчики с расхождениями

    def detail(kind, district, serial, model, category, account='', db_note='', device_id=None):
        details.append({'kind': kind, 'district': district, 'serial': serial, 'type': model or NO_TYPE,
                        'category': category, 'account': account, 'db_note': db_note, 'device_id': device_id})

    for norm, (district, raw, model, category, account) in records.items():
        category_code = map_category(category)
        label = CATEGORY_LABELS.get(category_code, NO_CATEGORY)
        family = type_family(model)
        cat['c1'][district, label] += 1
        types['c1'][district, family] += 1
        variants[family]['c1'][model or NO_TYPE] += 1
        stats = match[district]
        stats['total_1c'] += 1

        # тот же порядок поиска, что и в sync_1c_statuses
        if raw in by_raw:
            found = [by_raw[raw]]
        elif norm in by_norm:
            found = by_norm[norm]
        elif len(norm) >= 8 and norm[-8:] in by_last8:
            found = by_last8[norm[-8:]]
        elif len(norm) < 8 and norm.zfill(8) in by_last8:
            found = by_last8[norm.zfill(8)]
        else:
            found = []

        if not found:
            stats['only_1c'] += 1
            detail('only_1c', district, raw, model, label, account)
            continue
        matched_ids.update(row[0] for row in found)
        stats['matched'] += 1
        device = next((row for row in found if row[5] == 'active'), found[0])
        if device[5] != 'active':
            stats['not_active'] += 1
            detail('not_active', district, raw, model, label, account,
                   f'в базе: {STATUS_LABELS.get(device[5], device[5])}', device[0])
        if display_name(device[4]) != district:
            stats['region_diff'] += 1
            detail('region_diff', district, raw, model, label, account,
                   f'в базе район: {display_name(device[4])}', device[0])
        if category_code and device[3] != category_code:
            stats['category_diff'] += 1
            detail('category_diff', district, raw, model, label, account,
                   f'в базе категория: {CATEGORY_LABELS.get(device[3], NO_CATEGORY)}', device[0])

    for device_id, serial, model, category_code, region, device_status in db_rows:
        if status == 'active' and device_status != 'active':
            continue
        district = display_name(region)
        family = type_family(model)
        cat['db'][district, CATEGORY_LABELS.get(category_code, NO_CATEGORY)] += 1
        types['db'][district, family] += 1
        variants[family]['db'][model or NO_TYPE] += 1
        match[district]['total_db'] += 1
        if device_id not in matched_ids:
            match[district]['only_db'] += 1
            detail('only_db', district, serial, model, CATEGORY_LABELS.get(category_code, NO_CATEGORY),
                   db_note=f'в базе: {STATUS_LABELS.get(device_status, device_status)}', device_id=device_id)

    districts = sorted(match, key=_district_order)
    used_categories = {label for side in cat.values() for _d, label in side}
    categories = [label for label in CATEGORY_ORDER if label in used_categories]
    family_totals = Counter()
    for side in types.values():
        for (_district, family), count in side.items():
            family_totals[family] += count
    families = sorted(family_totals, key=lambda f: (f == NO_TYPE, -family_totals[f], f))

    return {
        'districts': districts,
        'categories': categories,
        'types': families,
        'cat': {side: dict(counter) for side, counter in cat.items()},
        'type': {side: dict(counter) for side, counter in types.items()},
        'variants': [
            {'family': f,
             'c1': ', '.join(f'{n} ({c})' for n, c in variants[f]['c1'].most_common()),
             'db': ', '.join(f'{n} ({c})' for n, c in variants[f]['db'].most_common())}
            for f in families
        ],
        'match': {d: dict(match[d]) for d in districts},
        'details': sorted(details, key=lambda r: (_district_order(r['district']), r['kind'], r['serial'])),
    }


def _district_order(name):
    """«01 …», «02 …» по номеру, затем остальные (ЖПЭС, «Без района»)."""
    return (not name[:2].isdigit(), name)


def filter_details(report, kind='diff', district='', search=''):
    """Счётчики с расхождениями: kind из DIFF_FILTERS, район и часть заводского номера."""
    kinds = {'only_1c', 'only_db'} if kind == 'diff' else {kind}
    search = search.strip().lower()
    return [row for row in report['details']
            if row['kind'] in kinds
            and (not district or row['district'] == district)
            and (not search or search in row['serial'].lower())]


# Колонка таблицы сверки -> фильтр списка (клик по числу)
COLUMN_FILTERS = {'diff': 'diff', **{key: key for key, _label in DIFF_KINDS}}


MATCH_COLUMNS = [
    ('total_1c', 'В 1С'),
    ('total_db', 'В базе'),
    ('diff', 'Разница'),
    ('matched', 'Найдены в базе'),
    ('only_1c', 'Только в 1С'),
    ('only_db', 'Только в базе'),
    ('not_active', 'В базе не активны'),
    ('region_diff', 'Другой район'),
    ('category_diff', 'Другая категория'),
]


def match_rows(report):
    """Строки сверки по РЭС и итоговая строка «Всего»."""
    total = Counter()
    rows = []
    for district in report['districts']:
        values = Counter(report['match'][district])
        total.update(values)
        rows.append({'name': district, 'values': _match_values(values)})
    return rows, {'name': 'Всего', 'values': _match_values(total)}


def _match_values(values):
    return [values['total_1c'] - values['total_db'] if key == 'diff' else values[key]
            for key, _label in MATCH_COLUMNS]


def pivot(report, kind, row_keys, column_keys, district_is_row):
    """
    Таблица для отчёта: kind - 'cat' или 'type'. Ячейка - (1С, база, разница).
    Первый столбец («Итого», чтобы не уезжал за край широкой таблицы) и последняя строка - итоги.
    """
    data = report[kind]

    def value(side, row, column):
        key = (row, column) if district_is_row else (column, row)
        return data[side].get(key, 0)

    def cell(c1, db):
        return (c1, db, c1 - db)

    rows = []
    for row in row_keys:
        cells = [cell(value('c1', row, col), value('db', row, col)) for col in column_keys]
        cells.insert(0, cell(sum(c[0] for c in cells), sum(c[1] for c in cells)))
        rows.append({'name': row, 'cells': cells})
    totals = [cell(sum(r['cells'][i][0] for r in rows), sum(r['cells'][i][1] for r in rows))
              for i in range(len(column_keys) + 1)]
    return {'columns': ['Итого'] + list(column_keys), 'rows': rows, 'total': {'name': 'Всего', 'cells': totals}}


def category_table(report):
    return pivot(report, 'cat', report['districts'], report['categories'], district_is_row=True)


def type_table(report):
    return pivot(report, 'type', report['types'], report['districts'], district_is_row=False)


# ---------- Открытие лицевых счетов и замены счётчиков ----------
OPERATIONS = [('open', 'Открыто счетов'), ('replace', 'Замен счётчиков')]
_DOCUMENT = re.compile(r'^\s*(Открытие сч[её]та|Замена сч[её]тчика)\b.*\bот\s+(\d{2}\.\d{2}\.\d{4})', re.IGNORECASE)


def parse_document(text):
    """«Замена счетчика 405 813 от 14.05.2026 13:15:05» -> ('replace', date). Другие документы - None."""
    match = _DOCUMENT.match(_cell(text))
    if not match:
        return None
    try:
        day = datetime.strptime(match.group(2), '%d.%m.%Y').date()
    except ValueError:
        return None
    return ('open' if match.group(1).lower().startswith('открытие') else 'replace'), day


def read_operations(path):
    """
    Операции из колонки «регистратор»: ([(район, категория, 'open'|'replace', дата)], errors).
    Открытие считается один раз на лицевой счёт, замена - один раз на заводской номер.
    В выгрузке у прибора виден только последний документ.
    """
    operations, errors, seen = [], [], set()
    for filename in sorted(os.listdir(path)):
        if not filename.lower().endswith('.xlsx') or filename.startswith('~$'):
            continue
        name = filename[:-5].strip()
        if not is_mapped(name):
            errors.append(f'{filename}: района нет в маппинге, файл пропущен')
            continue
        district = display_name(canonical_1c_name(name))
        try:
            df = pd.read_excel(os.path.join(path, filename), engine='calamine', dtype=str)
            columns = {str(c).strip().lower(): c for c in df.columns}
            col_account = next((c for low, c in columns.items() if 'лицев' in low), None)
            col_serial = next((c for low, c in columns.items() if 'завод' in low), None)
            col_category = next((c for low, c in columns.items() if 'категория' in low), None)
            col_document = next((c for low, c in columns.items() if 'регистратор' in low), None)
            if None in (col_account, col_serial, col_category, col_document):
                errors.append(f'{filename}: нет колонок «лицевой счет», «заводской №», «Категория» или «регистратор»')
                continue
            for account, serial, category, document in zip(
                    df[col_account], df[col_serial], df[col_category], df[col_document]):
                parsed = parse_document(document)
                if not parsed:
                    continue
                kind, day = parsed
                who = _cell(account) if kind == 'open' else _cell(serial)
                if who:
                    if (district, kind, who) in seen:
                        continue
                    seen.add((district, kind, who))
                label = CATEGORY_LABELS.get(map_category(_cell(category)), NO_CATEGORY)
                operations.append((district, label, kind, day))
        except Exception as e:
            errors.append(f'{filename}: {e}')
    return operations, errors


def periods(ref):
    """Четыре периода относительно даты выгрузки `ref`: [(название, подпись дат, начало, конец)]."""
    month_start = ref.replace(day=1)
    prev_month_end = month_start - timedelta(days=1)
    result = [
        ('Прошлый год', date(ref.year - 1, 1, 1), date(ref.year - 1, 12, 31)),
        ('Текущий год с начала года', date(ref.year, 1, 1), ref),
        ('Прошлый месяц', prev_month_end.replace(day=1), prev_month_end),
        ('Текущий месяц', month_start, ref),
    ]
    return [(title, f'{start:%d.%m.%Y} – {end:%d.%m.%Y}', start, end) for title, start, end in result]


def operations_table(operations, ref, group, district=None):
    """
    Таблица «строки × периоды». group: 'category' или 'district'. В ячейках строки подряд по каждому
    периоду: открыто счетов, замен. `district` ограничивает одним РЭС.
    """
    spans = [(start, end) for _title, _label, start, end in periods(ref)]
    counts = defaultdict(Counter)
    rows_seen = set()
    for op_district, category, kind, day in operations:
        if district and op_district != district:
            continue
        key = category if group == 'category' else op_district
        rows_seen.add(key)
        for index, (start, end) in enumerate(spans):
            if start <= day <= end:
                counts[key][index, kind] += 1

    if group == 'category':
        keys = [label for label in CATEGORY_ORDER if label in rows_seen]
    else:
        keys = sorted(rows_seen, key=_district_order)
    rows = [{'name': key, 'cells': [counts[key][index, kind] for index in range(len(spans)) for kind, _l in OPERATIONS]}
            for key in keys]
    total = [sum(row['cells'][i] for row in rows) for i in range(len(spans) * len(OPERATIONS))]
    return {'rows': rows, 'total': {'name': 'Всего', 'cells': total}}

