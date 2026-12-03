"""Номер уникален внутри производителя; у разных производителей может повторяться."""
import io
import os
import shutil
import tempfile
from unittest import mock

import openpyxl
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase

from meters import analysis_1c, serial_conflicts
from meters.lookup import Finder, Registry
from meters.matching import TypeSystems, key_1c, number_of
from meters.models import Device, MeterModel, SerialConflict
from meters.registration import register_devices_for_robot

TYPES = TypeSystems([('HXE110 KUK', '25'), ('HXE110', '5'), ('S12U16', '18'), ('ST12-HW06', '26'), ('P12S01', '22')])


def make(serial, system):
    return Device.objects.create(serial_number=serial, askue_id=system)


def model(name, system, code):
    return MeterModel.objects.create(model_name=name, catalog_code=code, phases=1, device_type_id=system,
                                     device_type_str='X', nominal_current='5')


class RegistryTests(TestCase):
    def setUp(self):
        self.sx = make('40561809', '18')
        self.hx = make('083140510121', '25')

    def test_same_producer_is_taken(self):
        for serial, system in (('40561809', '18'), ('040561809', '18'), ('40561809', '22'),
                               ('083140561809', '22'), ('40510121', '25'), ('83140510121', '5')):
            self.assertIsNotNone(Registry().taken(serial, system), (serial, system))
            self.assertIsNotNone(Registry([serial]).taken(serial, system), (serial, system))

    def test_other_producer_is_free(self):
        for serial, system in (('40561809', '25'), ('83240561809', '25'), ('40561809', '26'), ('40510121', '18')):
            self.assertIsNone(Registry().taken(serial, system), (serial, system))

    def test_unknown_system_is_cautious(self):
        self.assertIsNotNone(Registry().taken('40561809', ''))
        make('11112222', '')
        self.assertIsNotNone(Registry().taken('11112222', '25'))

    def test_different_numbers_with_same_tail_are_free(self):
        make('084600005124', '26')
        self.assertIsNone(Registry().taken('084700005124', '26'))

    def test_exclude_self_and_remember_added(self):
        self.assertIsNone(Registry().taken('040561809', '18', exclude_id=self.sx.id))
        registry = Registry(['55554444'])
        self.assertIsNone(registry.taken('55554444', '25'))
        registry.add(make('55554444', '25'))
        self.assertIsNotNone(registry.taken('83155554444', '5'))

    def test_database_constraint(self):
        make('40561809', '25')
        with self.assertRaises(IntegrityError), transaction.atomic():
            make('40561809', '18')


class ScreenRegistrationTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user('boss', password='x', is_staff=True, is_superuser=True))
        self.sx_model = model('S12U16', '18', '1')
        self.hx_model = model('HXE110 KUK', '25', '2')
        make('40561809', '18')

    def systems(self, serial='40561809'):
        return sorted(Device.objects.filter(serial_number=serial).values_list('askue_id', flat=True))

    def add(self, model_, serial='40561809'):
        self.client.post('/devices/add/', {'single_submit': '1', 'serial_number': serial, 'model': model_.id})

    def test_single(self):
        self.add(self.sx_model)
        self.assertEqual(self.systems(), ['18'])
        self.assertFalse(SerialConflict.objects.exists())
        self.add(self.hx_model)
        self.assertEqual(self.systems(), ['18', '25'])
        # отключение по обоим сразу запрещено, не дожидаясь часового пересчёта
        self.assertEqual(SerialConflict.objects.count(), 2)

    def test_list(self):
        self.client.post('/devices/add/', {'bulk_submit': '1', 'bulk_model': self.hx_model.id,
                                           'bulk_serials': '40561809\n70000001\n83170000001'})
        self.assertEqual(self.systems(), ['18', '25'])
        self.assertEqual(self.systems('70000001'), ['25'])
        self.assertEqual(self.systems('83170000001'), [])
        self.assertEqual(SerialConflict.objects.count(), 2)

    def test_excel_takes_system_from_model(self):
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.append(['serial_number', 'model_name', 'status', 'nominal_current', 'phase', 'askue_id', 'api_id'])
        sheet.append(['40561809', 'HXE110 KUK', 'active', '5', 1, '', ''])
        sheet.append(['40561809', 'S12U16', 'active', '5', 1, '', ''])
        data = io.BytesIO()
        book.save(data)
        self.client.post('/devices/upload/', {'excel_file': SimpleUploadedFile('d.xlsx', data.getvalue())})
        self.assertEqual(self.systems(), ['18', '25'])
        self.assertEqual(SerialConflict.objects.count(), 2)

    def test_rename(self):
        other = make('11110000', '25')
        busy = make('22220000', '5')
        self.client.post(f'/devices/edit/{other.id}/', {'serial_number': '83122220000'})
        other.refresh_from_db()
        self.assertEqual(other.serial_number, '11110000')
        self.client.post(f'/devices/edit/{other.id}/', {'serial_number': '40561809'})
        other.refresh_from_db()
        self.assertEqual(other.serial_number, '40561809')
        self.assertEqual(SerialConflict.objects.count(), 2)
        self.assertTrue(busy.pk)

    def test_robot_registration(self):
        source = [('40561809', '2'), ('40561809', '1'), ('90000001', '2'), ('83190000001', '2')]
        with mock.patch('meters.registration.get_new_devices_from_source', return_value=source):
            self.assertEqual(register_devices_for_robot('Hexing_KUK'), 2)
        self.assertEqual(self.systems(), ['18', '25'])
        self.assertEqual(self.systems('90000001'), ['25'])
        self.assertEqual(SerialConflict.objects.count(), 2)


class OneCDuplicateTests(TestCase):
    def test_key(self):
        records = {}
        def add(name):
            key, new = key_1c(records, '61007006', name, lambda r: r, TYPES)
            if new:
                records[key] = name
            return key, new
        self.assertEqual(add('HXE-110 KUK'), ('61007006', True))
        self.assertEqual(add('HXE-110'), ('61007006', False))       # тот же производитель
        self.assertEqual(add('ST-12'), (('61007006', 2), True))     # другой производитель
        self.assertEqual(add('ST-12'), (('61007006', 2), False))
        self.assertEqual(add('ГАММА'), ('61007006', False))         # тип неизвестен
        self.assertEqual(number_of(('61007006', 2)), '61007006')
        self.assertEqual(key_1c(records, '61007006', 'ST-12', lambda r: r, None), ('61007006', False))

    def folder(self):
        path = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, path)
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.append(['Заводской №', 'Счетчик', 'Категория'])
        sheet.append(['61007006', 'HXE-110 KUK', 'Население'])
        sheet.append(['61007006', 'ST-12', 'Население'])
        book.save(os.path.join(path, 'Чаткал.xlsx'))
        return path

    def test_reader_keeps_both_producers(self):
        path = self.folder()
        records, duplicates, errors = analysis_1c.read_1c_folder(path, TYPES)
        self.assertEqual((len(records), duplicates, errors), (2, 0, []))
        records, duplicates, _errors = analysis_1c.read_1c_folder(path)
        self.assertEqual((len(records), duplicates), (1, 1))

    def test_both_lines_are_a_conflict_for_off(self):
        records, _d, _e = analysis_1c.read_1c_folder(self.folder(), TYPES)
        result = serial_conflicts.find_conflicts(records, [(1, '61007006')])
        self.assertIn(1, result)
        self.assertIn('в 1С', result[1])
