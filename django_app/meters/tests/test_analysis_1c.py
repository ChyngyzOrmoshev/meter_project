"""Отчёт «Анализ 1С и базы»: объединение названий типов, чтение выгрузки, сравнение с базой, страница и Excel."""
import io
import os
import shutil
import tempfile
from datetime import date
from unittest import mock

import openpyxl
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, override_settings

from meters import analysis_1c
from meters.models import Device, MeterModel, Region
from meters.region_mapping import expected_1c_files

HEADER = ['№', 'лицевой счет', 'счетчик', 'заводской №', 'Категория']
LOCMEM = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}


def write_xlsx(path, rows):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(HEADER)
    for row in rows:
        sheet.append(row)
    book.save(path)


class TypeFamilyTests(SimpleTestCase):
    def test_spellings_of_one_type_are_merged(self):
        for names, family in (
            (('СЕ-308', 'CE308-S34.746', 'CE308-S31.543'), 'CE308'),
            (('СЕ-303 380В', 'CE303-S31.543'), 'CE303'),
            (('ST-12', 'ST12-HW06', 'ST12'), 'ST12'),
            (('DTZY217', 'DTZY-217 CT', 'DTZY-217'), 'DTZY217'),
            (('HXE-110  KUK', 'HXE110 KUK', 'HXE-110', 'HXE110'), 'HXE110'),
            (('P12SO1', 'P12S01'), 'P12S01'),
            (('S34U18 CT/VT', 'S34U18 CT', 'S34U18'), 'S34U18'),
            (('ПСЧ-4ТМ СТ/VТ', 'ПСЧ-4ТМ'), 'ПСЧ4ТМ'),
        ):
            for name in names:
                self.assertEqual(analysis_1c.type_family(name), family, name)

    def test_different_types_stay_apart(self):
        self.assertNotEqual(analysis_1c.type_family('ST34-HW08'), analysis_1c.type_family('ST3C-HW08'))
        self.assertNotEqual(analysis_1c.type_family('S12U16'), analysis_1c.type_family('S34U18'))

    def test_russian_names_are_not_mixed_alphabet(self):
        self.assertEqual(analysis_1c.type_family('СЭТ4ТМ.03'), 'СЭТ4ТМ.03')
        self.assertEqual(analysis_1c.type_family('СЭТ4ТМ,03'), 'СЭТ4ТМ.03')

    def test_empty(self):
        self.assertEqual(analysis_1c.type_family(''), analysis_1c.NO_TYPE)
        self.assertEqual(analysis_1c.type_family(None), analysis_1c.NO_TYPE)


@override_settings(CACHES=LOCMEM)
class AnalysisReportTests(TestCase):
    def setUp(self):
        cache.clear()
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        patcher = mock.patch('meters.management.commands.sync_1c_statuses.BASE_1C_PATH', self.base)
        patcher.start()
        self.addCleanup(patcher.stop)

        suzak = Region.objects.create(name='03 Сузак')
        manas = Region.objects.create(name='01 Манас')
        model = MeterModel.objects.create(catalog_code='C1', model_name='CE308-S34.746', digit_capacity='6', phases=3)

        def device(serial, region, category, status='active'):
            Device.objects.create(serial_number=serial, region=region, category=category, status=status, model=model)

        device('10000001', suzak, 'population')
        device('0010000002', suzak, 'commercial')            # в 1С без ведущих нулей, категория другая
        device('10000003', manas, 'population')              # в 1С числится в Сузаке
        device('10000004', suzak, 'population', 'inactive')  # есть в 1С, в базе отключён
        device('10000009', suzak, 'population')              # только в базе

        self.folder = os.path.join(self.base, '2026-12-03')
        os.mkdir(self.folder)
        write_xlsx(os.path.join(self.folder, 'Сузак ЭC.xlsx'), [  # латинская C, как в настоящей выгрузке
            [1, 'a', 'СЕ-308', '10000001', 'Бытовые'],
            [2, 'b', 'СЕ-308', '10000002', 'Бытовые'],
            [3, 'c', 'СЕ-308', '10000003', 'Бытовые'],
            [4, 'd', 'СЕ-308', '10000004', 'Бытовые'],
            [5, 'e', 'S12U16', '10000005', 'Бюджет'],
            [6, 'f', 'S12U16', '10000005', 'Бюджет'],                 # повтор номера
            [None, 'Количество ПУ', None, None, None],                # итоговые строки выгрузки
        ])

    def report(self, status='active'):
        records, duplicates, errors = analysis_1c.read_1c_folder(self.folder)
        self.assertEqual(errors, [])
        return records, duplicates, analysis_1c.build_report(records, analysis_1c.load_db_devices(), status)

    def test_reading_skips_totals_and_counts_duplicates(self):
        records, duplicates, _report = self.report()
        self.assertEqual(len(records), 5)
        self.assertEqual(duplicates, 1)
        self.assertEqual(records['10000001'][0], '03 Сузак')

    def test_match_by_serial(self):
        _r, _d, report = self.report()
        self.assertEqual(report['match']['03 Сузак'], {
            'total_1c': 5, 'matched': 4, 'only_1c': 1, 'not_active': 1, 'region_diff': 1,
            'category_diff': 1, 'total_db': 3, 'only_db': 1,
        })
        self.assertEqual(report['match']['01 Манас'], {'total_db': 1})

    def test_diff_lists(self):
        _r, _d, report = self.report()

        def found(**kwargs):
            return [(r['kind'], r['serial']) for r in analysis_1c.filter_details(report, **kwargs)]

        self.assertEqual(found(), [('only_1c', '10000005'), ('only_db', '10000009')])
        self.assertEqual(found(kind='only_db'), [('only_db', '10000009')])
        self.assertEqual(found(kind='not_active'), [('not_active', '10000004')])
        self.assertEqual(found(kind='region_diff'), [('region_diff', '10000003')])
        self.assertEqual(found(kind='category_diff'), [('category_diff', '10000002')])
        self.assertEqual(found(district='01 Манас'), [])
        self.assertEqual(found(search='0009'), [('only_db', '10000009')])
        only_1c = analysis_1c.filter_details(report, 'only_1c')[0]
        self.assertEqual((only_1c['type'], only_1c['account'], only_1c['category']), ('S12U16', 'e', 'Бюджет'))

    def test_diff_page_link_and_excel(self):
        from datetime import datetime

        from meters.models import Reading
        Reading.objects.create(device=Device.objects.get(serial_number='10000009'), direction='aplus',
                               timestamp=datetime(2026, 11, 20), reading_value=1)
        client = self.client_admin()
        response = client.get('/reports/1c-analysis/')
        self.assertContains(response, '/reports/1c-analysis/diff/?folder=2026-12-03&status=active&kind=only_1c')
        response = client.get('/reports/1c-analysis/diff/')
        self.assertEqual(response.context['total'], 2)
        self.assertContains(response, '10000005')
        self.assertContains(response, '20.11.2026')
        self.assertNotContains(response, '{{')
        response = client.get('/reports/1c-analysis/diff/xlsx/', {'kind': 'only_db'})
        rows = list(openpyxl.load_workbook(io.BytesIO(response.content)).active.iter_rows(values_only=True))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][:4], ('Только в базе', '03 Сузак', '10000009', 'CE308-S34.746'))
        self.assertEqual(rows[1][7], '20.11.2026')

    def test_all_statuses_includes_inactive(self):
        _r, _d, report = self.report('all')
        self.assertEqual(report['match']['03 Сузак']['total_db'], 4)

    def test_pivot_by_category_and_type(self):
        _r, _d, report = self.report()
        table = analysis_1c.category_table(report)
        self.assertEqual(table['columns'], ['Итого', 'Население', 'Коммерческие', 'Бюджет'])
        suzak = next(r for r in table['rows'] if r['name'] == '03 Сузак')
        self.assertEqual(suzak['cells'], [(5, 3, 2), (4, 2, 2), (0, 1, -1), (1, 0, 1)])
        self.assertEqual(table['total']['cells'][0], (5, 4, 1))

        types = analysis_1c.type_table(report)
        self.assertEqual(types['columns'], ['Итого', '01 Манас', '03 Сузак'])
        rows = {r['name']: r['cells'] for r in types['rows']}
        self.assertEqual(rows['CE308'], [(4, 4, 0), (0, 1, -1), (4, 3, 1)])
        self.assertEqual(rows['S12U16'], [(1, 0, 1), (0, 0, 0), (1, 0, 1)])

    def test_folder_list_marks_incomplete_and_report_prefers_complete(self):
        full = os.path.join(self.base, '2026-12-02')
        os.mkdir(full)
        for name in expected_1c_files():
            write_xlsx(os.path.join(full, f'{name}.xlsx'), [[1, 'a', 'S12U16', '1', 'Бытовые']])
            Region.objects.get_or_create(name=__import__('meters.region_mapping', fromlist=['x']).REGION_MAPPING[name])
        self.assertEqual(analysis_1c.available_folders(self.base), [('2026-12-03', False), ('2026-12-02', True)])

        client = self.client_admin()
        self.assertEqual(client.get('/reports/1c-analysis/').context['folder'], '2026-12-02')
        self.assertEqual(client.get('/reports/1c-analysis/', {'folder': '2026-12-03'}).context['folder'], '2026-12-03')
        self.assertEqual(client.get('/reports/1c-analysis/', {'folder': '../../etc'}).context['folder'], '2026-12-02')

    def client_admin(self):
        client = Client()
        client.force_login(User.objects.create_user('adm', password='x', is_staff=True))
        return client

    def test_page_modes_and_excel(self):
        client = self.client_admin()
        for mode in ('compare', 'c1', 'db'):
            response = client.get('/reports/1c-analysis/', {'mode': mode})
            self.assertContains(response, 'CE308')
            self.assertNotContains(response, '{{')
        response = client.get('/reports/1c-analysis/xlsx/', {'folder': '2026-12-03'})
        book = openpyxl.load_workbook(io.BytesIO(response.content))
        self.assertEqual(book.sheetnames, ['Сверка по РЭС', 'По категориям', 'По типам', 'Объединение типов'])
        rows = {r[0]: r[1:] for r in book['По типам'].iter_rows(min_row=3, values_only=True)}
        self.assertEqual(rows['S12U16'][:3], (1, 0, 1))

    def test_no_folders(self):
        shutil.rmtree(self.folder)
        client = self.client_admin()
        self.assertContains(client.get('/reports/1c-analysis/'), 'нет выгрузок')
        self.assertEqual(client.get('/reports/1c-analysis/xlsx/').status_code, 404)

    def test_requires_rights(self):
        client = Client()
        client.force_login(User.objects.create_user('guest', password='x'))
        self.assertEqual(client.get('/reports/1c-analysis/').status_code, 302)


class ParseDocumentTests(SimpleTestCase):
    def test_open_and_replace(self):
        self.assertEqual(analysis_1c.parse_document('Открытие счета 81 280 от 15.12.2025 12:00:02'),
                         ('open', date(2025, 12, 15)))
        self.assertEqual(analysis_1c.parse_document('Замена счетчика 405 813 от 14.05.2026 13:15:05'),
                         ('replace', date(2026, 5, 14)))

    def test_other_documents_are_ignored(self):
        for text in ('Баланс 20 124 от 31.10.2023 23:59:44', 'Перенос абонента 000000001 от 09.09.2026 15:31:29',
                     'Замена счетчика без даты', '', None):
            self.assertIsNone(analysis_1c.parse_document(text), text)

    def test_periods(self):
        spans = [(start, end) for _t, _l, start, end in analysis_1c.periods(date(2026, 1, 10))]
        self.assertEqual(spans, [
            (date(2025, 1, 1), date(2025, 12, 31)),
            (date(2026, 1, 1), date(2026, 1, 10)),
            (date(2025, 12, 1), date(2025, 12, 31)),   # прошлый месяц через границу года
            (date(2026, 1, 1), date(2026, 1, 10)),
        ])


@override_settings(CACHES=LOCMEM)
class OperationsReportTests(TestCase):
    def setUp(self):
        cache.clear()
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        patcher = mock.patch('meters.management.commands.sync_1c_statuses.BASE_1C_PATH', self.base)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.folder = os.path.join(self.base, '2026-12-03')
        os.mkdir(self.folder)
        header = ['лицевой счет', 'заводской №', 'Категория', 'регистратор']

        def write(name, rows):
            book = openpyxl.Workbook()
            book.active.append(header)
            for row in rows:
                book.active.append(row)
            book.save(os.path.join(self.folder, name))

        write('Сузак ЭC.xlsx', [
            ['1', '101', 'Бытовые', 'Открытие счета 1 от 15.05.2025 12:00:00'],     # прошлый год
            ['1', '102', 'Бытовые', 'Открытие счета 2 от 15.05.2025 12:00:00'],     # тот же счёт - один раз
            ['2', '103', 'Бытовые', 'Замена счетчика 3 от 31.12.2025 23:00:00'],    # прошлый год
            ['3', '104', 'Бюджет', 'Замена счетчика 4 от 10.11.2026 10:00:00'],     # год + прошлый месяц
            ['4', '105', 'Бюджет', 'Открытие счета 5 от 02.12.2026 10:00:00'],      # год + текущий месяц
            ['5', '106', 'Бюджет', 'Замена счетчика 6 от 04.12.2026 10:00:00'],     # позже даты выгрузки
            ['6', '107', 'Бытовые', 'Баланс 7 от 31.10.2023 23:59:00'],
            ['Количество ПУ', None, None, None],
        ])
        write('Манас РЭС.xlsx', [
            ['1', '201', 'Бытовые', 'Замена счетчика 1 от 01.12.2026 10:00:00'],    # счёт «1» другого района
        ])

    def test_table_by_category_and_district(self):
        operations, errors = analysis_1c.read_operations(self.folder)
        self.assertEqual(errors, [])
        ref = date(2026, 12, 3)
        table = analysis_1c.operations_table(operations, ref, 'category')
        rows = {r['name']: r['cells'] for r in table['rows']}
        #                     прошлый год | с начала года | прошлый месяц | текущий месяц  (открыто, замен)
        self.assertEqual(rows['Население'], [1, 1, 0, 1, 0, 0, 0, 1])
        self.assertEqual(rows['Бюджет'], [0, 0, 1, 1, 0, 1, 1, 0])
        self.assertEqual(table['total']['cells'], [1, 1, 1, 2, 0, 1, 1, 1])

        by_district = analysis_1c.operations_table(operations, ref, 'district')
        self.assertEqual([r['name'] for r in by_district['rows']], ['01 Манас', '03 Сузак'])
        only = analysis_1c.operations_table(operations, ref, 'category', '01 Манас')
        self.assertEqual(only['total']['cells'], [0, 0, 0, 1, 0, 0, 0, 1])

    def test_page_filter_and_excel(self):
        client = Client()
        client.force_login(User.objects.create_user('adm', password='x', is_staff=True))
        response = client.get('/reports/1c-operations/')
        self.assertContains(response, 'Прошлый год')
        self.assertContains(response, '01.11.2026 – 30.11.2026')
        self.assertNotContains(response, '{{')
        self.assertEqual(len(response.context['sections']), 2)
        response = client.get('/reports/1c-operations/', {'district': '03 Сузак'})
        self.assertEqual(len(response.context['sections']), 1)
        self.assertEqual(response.context['periods'][1]['opened'], 1)
        response = client.get('/reports/1c-operations/xlsx/')
        book = openpyxl.load_workbook(io.BytesIO(response.content))
        self.assertEqual(book.sheetnames, ['По категориям', 'По РЭС - ЭС'])
        rows = {r[0]: r[1:] for r in book['По категориям'].iter_rows(min_row=3, values_only=True) if r[0]}
        self.assertEqual(rows['Всего'], (1, 1, 1, 2, 0, 1, 1, 1))
