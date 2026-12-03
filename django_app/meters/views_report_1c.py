"""Отчёты по выгрузке 1С: «Анализ 1С и базы» и «Открытие счетов и замены» (расчёт - в analysis_1c.py)."""
import hashlib
import os
from datetime import date
from io import BytesIO

from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import Max
from django.http import HttpResponse
from django.shortcuts import render
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import analysis_1c
from .matching import db_type_systems
from .management.commands import sync_1c_statuses
from .models import Reading
from .views import is_allowed_user

MODES = [('compare', 'Сравнение'), ('c1', 'Только 1С'), ('db', 'Только база')]
CACHE_SEC = 600  # база меняется роботами: кэш отчёта живёт 10 минут


def _pick_folder(request):
    """Список папок выгрузок и выбранная: (folders, folder, путь). По умолчанию последняя полная."""
    base = sync_1c_statuses.BASE_1C_PATH
    folders = analysis_1c.available_folders(base)
    names = [name for name, _complete in folders]
    folder = request.GET.get('folder', '')
    if folder not in names:  # только имена из списка: путь из запроса не собирается
        folder = next((name for name, complete in folders if complete), names[0] if names else '')
    return folders, folder, os.path.join(base, folder) if folder else ''


def _cache_key(kind, path):
    signature = hashlib.md5(f'{path}|{analysis_1c.folder_signature(path)}'.encode()).hexdigest()
    return f'{kind}:{signature}'


def _load(request):
    """Параметры запроса и отчёт: (folders, folder, status, data или None)."""
    folders, folder, path = _pick_folder(request)
    status = request.GET.get('status', 'active')
    if status not in dict(analysis_1c.STATUS_CHOICES):
        status = 'active'
    if not folder:
        return folders, folder, status, None

    key = f'{_cache_key("analysis_1c", path)}:{status}'
    data = None if request.GET.get('refresh') else cache.get(key)
    if data is None:
        records, duplicates, errors = analysis_1c.read_1c_folder(path, db_type_systems())
        data = {
            'report': analysis_1c.build_report(records, analysis_1c.load_db_devices(), status),
            'duplicates': duplicates,
            'errors': errors,
        }
        cache.set(key, data, CACHE_SEC)
    return folders, folder, status, data


@login_required
@user_passes_test(is_allowed_user)
def report_1c_analysis(request):
    folders, folder, status, data = _load(request)
    mode = request.GET.get('mode', 'compare')
    if mode not in dict(MODES):
        mode = 'compare'
    context = {
        'folders': folders,
        'folder': folder,
        'status': status,
        'status_choices': analysis_1c.STATUS_CHOICES,
        'mode': mode,
        'modes': MODES,
        'has_data': data is not None,
    }
    if data is not None:
        report = data['report']
        rows, total = analysis_1c.match_rows(report)
        keys = [key for key, _label in analysis_1c.MATCH_COLUMNS]

        def linked(row, district):
            cells = [(value, analysis_1c.COLUMN_FILTERS.get(key) if value else None)
                     for key, value in zip(keys, row['values'])]
            return {'name': row['name'], 'district': district, 'cells': cells}

        context.update({
            'folder_complete': dict(folders).get(folder, False),
            'errors': data['errors'],
            'duplicates': data['duplicates'],
            'match_columns': [label for _key, label in analysis_1c.MATCH_COLUMNS],
            'match_rows': [linked(row, row['name']) for row in rows],
            'match_total': linked(total, ''),
            'summary': list(zip([label for _key, label in analysis_1c.MATCH_COLUMNS], total['values'])),
            'sections': [
                {'title': 'По категориям', 'first': 'РЭС / ЭС', 'table': analysis_1c.category_table(report)},
                {'title': 'По типам ПУ', 'first': 'Тип ПУ', 'table': analysis_1c.type_table(report)},
            ],
            'variants': report['variants'],
        })
    return render(request, 'meters/report_1c_analysis.html', context)


# ---------- Списки счётчиков с расхождениями ----------
DIFF_PAGE_SIZE = 100
DIFF_HEADERS = ['Расхождение', 'РЭС / ЭС', 'Заводской №', 'Тип ПУ', 'Категория', 'Лицевой счёт',
                'Что в базе', 'Последнее показание']


def _diff_selection(request):
    """Параметры списка и отобранные счётчики: (folders, folder, status, params, rows или None)."""
    folders, folder, status, data = _load(request)
    kind = request.GET.get('kind', 'diff')
    if kind not in dict(analysis_1c.DIFF_FILTERS):
        kind = 'diff'
    district = request.GET.get('district', '')
    search = request.GET.get('search', '').strip()
    params = {'kind': kind, 'district': district, 'search': search, 'districts': []}
    if data is None:
        return folders, folder, status, params, None
    params['districts'] = data['report']['districts']
    if district and district not in data['report']['districts']:
        params['district'] = district = ''
    return folders, folder, status, params, analysis_1c.filter_details(data['report'], kind, district, search)


def _with_readings(rows):
    """Копии строк с названием расхождения и датой последнего показания (для приборов, что есть в базе)."""
    ids = [row['device_id'] for row in rows if row['device_id']]
    last = {}
    for start in range(0, len(ids), 1000):
        chunk = Reading.objects.filter(device_id__in=ids[start:start + 1000]) \
            .values('device_id').annotate(last=Max('timestamp'))
        last.update({item['device_id']: item['last'] for item in chunk})
    labels = dict(analysis_1c.DIFF_KINDS)
    result = []
    for row in rows:
        day = last.get(row['device_id'])
        result.append({**row, 'kind_label': labels[row['kind']],
                       'last_reading': f'{day:%d.%m.%Y}' if day else ('нет' if row['device_id'] else '')})
    return result


@login_required
@user_passes_test(is_allowed_user)
def report_1c_diff(request):
    folders, folder, status, params, rows = _diff_selection(request)
    context = {'folders': folders, 'folder': folder, 'status': status, 'has_data': rows is not None,
               'status_choices': analysis_1c.STATUS_CHOICES, 'kinds': analysis_1c.DIFF_FILTERS, **params}
    if rows is not None:
        page = Paginator(rows, DIFF_PAGE_SIZE).get_page(request.GET.get('page'))
        query = request.GET.copy()
        query.pop('page', None)
        context.update({
            'page_obj': page,
            'rows': _with_readings(page.object_list),
            'total': len(rows),
            'query': query.urlencode(),
        })
    return render(request, 'meters/report_1c_diff.html', context)


@login_required
@user_passes_test(is_allowed_user)
def report_1c_diff_xlsx(request):
    _folders, folder, _status, _params, rows = _diff_selection(request)
    if rows is None:
        return HttpResponse('Нет выгрузок 1С', status=404)
    book = Workbook()
    sheet = book.active
    sheet.title = 'Расхождения'
    sheet.append(DIFF_HEADERS)
    for row in _with_readings(rows):
        sheet.append([row['kind_label'], row['district'], row['serial'], row['type'], row['category'],
                      row['account'], row['db_note'], row['last_reading']])
    _style_head(sheet, 1)
    for index, width in enumerate([20, 20, 22, 22, 16, 18, 34, 20], 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions

    output = BytesIO()
    book.save(output)
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="diff_1c_{folder}.xlsx"'
    return response


# ---------- Excel ----------
HEAD_FILL = PatternFill(start_color='2d3e50', end_color='2d3e50', fill_type='solid')


def _style_head(sheet, rows):
    for row in sheet.iter_rows(min_row=1, max_row=rows):
        for cell in row:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = HEAD_FILL
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)


def _pivot_sheet(sheet, first, table):
    top, sub = [first], ['']
    for column in table['columns']:
        top += [column, '', '']
        sub += ['1С', 'База', 'Разница']
    sheet.append(top)
    sheet.append(sub)
    for index in range(len(table['columns'])):
        start = 2 + index * 3
        sheet.merge_cells(start_row=1, start_column=start, end_row=1, end_column=start + 2)
    sheet.merge_cells(start_row=1, start_column=1, end_row=2, end_column=1)
    for row in table['rows'] + [table['total']]:
        sheet.append([row['name']] + [number for cell in row['cells'] for number in cell])
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True)
    _style_head(sheet, 2)
    sheet.column_dimensions['A'].width = 22
    for index in range(2, sheet.max_column + 1):
        sheet.column_dimensions[get_column_letter(index)].width = 10
    sheet.freeze_panes = 'B3'


@login_required
@user_passes_test(is_allowed_user)
def report_1c_analysis_xlsx(request):
    _folders, folder, status, data = _load(request)
    if data is None:
        return HttpResponse('Нет выгрузок 1С', status=404)
    report = data['report']

    book = Workbook()
    sheet = book.active
    sheet.title = 'Сверка по РЭС'
    sheet.append(['РЭС / ЭС'] + [label for _key, label in analysis_1c.MATCH_COLUMNS])
    rows, total = analysis_1c.match_rows(report)
    for row in rows + [total]:
        sheet.append([row['name']] + row['values'])
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True)
    _style_head(sheet, 1)
    sheet.column_dimensions['A'].width = 22
    for index in range(2, sheet.max_column + 1):
        sheet.column_dimensions[get_column_letter(index)].width = 18
    sheet.append([])
    sheet.append([f'Выгрузка 1С: {folder}. Приборы базы: {dict(analysis_1c.STATUS_CHOICES)[status].lower()}.'])

    _pivot_sheet(book.create_sheet('По категориям'), 'РЭС / ЭС', analysis_1c.category_table(report))
    _pivot_sheet(book.create_sheet('По типам'), 'Тип ПУ', analysis_1c.type_table(report))

    names = book.create_sheet('Объединение типов')
    names.append(['Тип в отчёте', 'Как записан в 1С', 'Как записан в базе'])
    for item in report['variants']:
        names.append([item['family'], item['c1'], item['db']])
    _style_head(names, 1)
    names.column_dimensions['A'].width = 18
    names.column_dimensions['B'].width = 60
    names.column_dimensions['C'].width = 80

    output = BytesIO()
    book.save(output)
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="analysis_1c_{folder}.xlsx"'
    return response


# ---------- Открытие счетов и замены ----------
def _load_operations(request):
    """(folders, folder, дата выгрузки, район, data или None)."""
    folders, folder, path = _pick_folder(request)
    if not folder:
        return folders, folder, None, '', None
    key = _cache_key('operations_1c', path)
    data = None if request.GET.get('refresh') else cache.get(key)
    if data is None:
        operations, errors = analysis_1c.read_operations(path)
        data = {'operations': operations, 'errors': errors}
        cache.set(key, data, CACHE_SEC)
    district = request.GET.get('district', '')
    if district not in {op[0] for op in data['operations']}:
        district = ''
    return folders, folder, date.fromisoformat(folder), district, data


def _operation_sections(operations, ref, district):
    sections = [{'title': 'По категориям', 'first': 'Категория',
                 'table': analysis_1c.operations_table(operations, ref, 'category', district)}]
    if not district:
        sections.append({'title': 'По РЭС / ЭС', 'first': 'РЭС / ЭС',
                         'table': analysis_1c.operations_table(operations, ref, 'district')})
    return sections


@login_required
@user_passes_test(is_allowed_user)
def report_1c_operations(request):
    folders, folder, ref, district, data = _load_operations(request)
    context = {'folders': folders, 'folder': folder, 'district': district, 'has_data': data is not None}
    if data is not None:
        sections = _operation_sections(data['operations'], ref, district)
        total = sections[0]['table']['total']['cells']
        spans = analysis_1c.periods(ref)
        context.update({
            'errors': data['errors'],
            'folder_complete': dict(folders).get(folder, False),
            'districts': sorted({op[0] for op in data['operations']}),
            'periods': [{'title': title, 'dates': dates, 'opened': total[i * 2], 'replaced': total[i * 2 + 1]}
                        for i, (title, dates, _s, _e) in enumerate(spans)],
            'operation_labels': [label for _kind, label in analysis_1c.OPERATIONS] * len(spans),
            'sections': sections,
        })
    return render(request, 'meters/report_1c_operations.html', context)


@login_required
@user_passes_test(is_allowed_user)
def report_1c_operations_xlsx(request):
    _folders, folder, ref, district, data = _load_operations(request)
    if data is None:
        return HttpResponse('Нет выгрузок 1С', status=404)
    spans = analysis_1c.periods(ref)
    book = Workbook()
    book.remove(book.active)
    for section in _operation_sections(data['operations'], ref, district):
        sheet = book.create_sheet(section['title'].replace('/', '-'))
        top, sub = [section['first']], ['']
        for title, dates, _start, _end in spans:
            top += [f'{title} ({dates})', '']
            sub += [label for _kind, label in analysis_1c.OPERATIONS]
        sheet.append(top)
        sheet.append(sub)
        for index in range(len(spans)):
            sheet.merge_cells(start_row=1, start_column=2 + index * 2, end_row=1, end_column=3 + index * 2)
        sheet.merge_cells(start_row=1, start_column=1, end_row=2, end_column=1)
        table = section['table']
        for row in table['rows'] + [table['total']]:
            sheet.append([row['name']] + row['cells'])
        for cell in sheet[sheet.max_row]:
            cell.font = Font(bold=True)
        _style_head(sheet, 2)
        sheet.row_dimensions[1].height = 32
        sheet.column_dimensions['A'].width = 22
        for index in range(2, sheet.max_column + 1):
            sheet.column_dimensions[get_column_letter(index)].width = 18
        sheet.append([])
        sheet.append([f'Выгрузка 1С: {folder}' + (f', {district}' if district else '')
                      + '. У прибора учитывается только последний документ.'])

    output = BytesIO()
    book.save(output)
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="operations_1c_{folder}.xlsx"'
    return response

