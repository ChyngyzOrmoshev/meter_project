"""Чей это счётчик: данные одной системы учёта не применяются к приборам другой."""
import io
import json
import os
import shutil
import tempfile
from datetime import timedelta
from unittest import mock

import pandas as pd
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from meters import matching
from meters.management.commands import sync_1c_statuses, sync_inhemeter, sync_star
from meters.management.commands.sync_hxn import Command as HxnCommand
from meters.models import CompareResult, Device, MeterModel, Reading, Region, RelayTask
from meters.onec_service import OneCService
from meters.region_mapping import expected_1c_files
from meters.tests.test_process_relay_tasks import MODULE, WorkerBase
from meters.utils import get_robot_devices
from meters.views_relay import find_debtor_device


def model(name):
    return MeterModel.objects.get_or_create(
        catalog_code=name, defaults={'model_name': name, 'digit_capacity': '6', 'phases': 3})[0]


def device(serial, system, type_name, **extra):
    return Device.objects.create(serial_number=serial, askue_id=system, model=model(type_name), **extra)


class SerialIndexTests(TestCase):
    def test_number_written_differently_is_the_same(self):
        for a, b in (('083141013041', '41013041'), ('083141013041', '83141013041'), ('00702384', '702384'),
                     ('000012345', '12345')):
            self.assertTrue(matching.same_number(matching.norm_serial(a), matching.norm_serial(b)), (a, b))

    def test_same_last_eight_digits_are_not_enough_for_robots(self):
        self.assertFalse(matching.same_number('84600005124', '84700005124'))
        index = matching.SerialIndex([Device(serial_number='084600005124')])
        self.assertIsNone(index.find('084700005124'))

    def test_ambiguous_ending_selects_nobody(self):
        index = matching.SerialIndex([Device(serial_number='084600005124'), Device(serial_number='084700005124')])
        self.assertIsNone(index.find('00005124'))
        self.assertEqual(index.find('84700005124').serial_number, '084700005124')

    def test_inactive_exact_does_not_hand_data_to_similar_meter(self):
        device('41013041', '25', 'HXE310 KUK', status='inactive')
        device('083141013041', '25', 'HXE310 KUK')
        self.assertIsNone(matching.robot_index('Hexing_KUK').find('41013041'))

    def test_active_one_of_leading_zero_duplicates(self):
        device('084151086774', '14', 'DDS26D', status='inactive')
        active = device('84151086774', '14', 'DDS26D')
        self.assertEqual(matching.robot_index('Star').find('0084151086774'), active)


class RobotScopeTests(TestCase):
    def test_sanxing_old_and_new_are_different_systems(self):
        old = device('11848001', '22', 'P12S01', api_id='SX')
        new = device('40561430', '18', 'S12U16', api_id='SX')
        self.assertEqual(list(get_robot_devices('Sanxing_old')), [old])
        self.assertEqual(list(get_robot_devices('Sanxing_new_100A')), [new])
        self.assertIsNone(matching.robot_index('Sanxing_old').find('40561430'))

    def run_with_fake_db(self, module_path, call):
        cursor = mock.MagicMock()
        with mock.patch(f'{module_path}.connection') as connection, mock.patch(f'{module_path}.transaction'):
            connection.cursor.return_value.__enter__.return_value = cursor
            call()
        return [row[0] for args in cursor.executemany.call_args_list for row in args[0][1]]

    def xml(self, *numbers):
        rows = ''.join(f'<mreadings><meterNo>{n}</meterNo><paramId>1</paramId><value>5</value>'
                       f'<timestamp>2026-12-01 00:00</timestamp></mreadings>' for n in numbers)
        return f'<root>{rows}</root>'.encode()

    def test_star_robot_writes_only_star_meters(self):
        star = device('084151086156', '14', 'DDS26D')
        device('41013041', '25', 'HXE310 KUK')
        command = sync_star.Command(stdout=io.StringIO(), stderr=io.StringIO())
        written = self.run_with_fake_db(
            'meters.management.commands.sync_star',
            lambda: command._import_xml_stream(io.BytesIO(self.xml('84151086156', '41013041'))))
        self.assertEqual(written, [star.id])

    def test_inhemeter_robot_writes_only_its_meters(self):
        own = device('37143544692', '6', 'DTZ-1513')
        device('37143544693', '24', 'DTZY-217')
        command = sync_inhemeter.Command(stdout=io.StringIO(), stderr=io.StringIO())
        command.days, command.verbose = 2, False
        command.host = command.port = command.user = command.password = command.db = ''
        now = timezone.now()
        source = [(now, '037143544692', '5'), (now, '37143544693', '6')]
        with mock.patch.object(sync_inhemeter.mysql.connector, 'connect') as connect:
            connect.return_value.cursor.return_value.fetchall.return_value = source
            written = self.run_with_fake_db('meters.management.commands.sync_inhemeter', command.sync)
        self.assertEqual(written, [own.id])

    def test_hexing_pop_robot_does_not_write_sanxing(self):
        pop = device('083141035832', '5', 'HXE110')
        device('41035833', '18', 'S12U16')
        command = HxnCommand(stdout=io.StringIO(), stderr=io.StringIO())
        command.verbose = False
        data = self.xml('41035832', '41035833').replace(b'2026-12-01 00:00', b'01.12.2026 00:00:00')
        written = self.run_with_fake_db('meters.management.commands.sync_hxn',
                                        lambda: command._parse_and_import(data))
        self.assertEqual(written, [pop.id])


class Match1CTests(TestCase):
    def setUp(self):
        self.s12 = device('040561430', '18', 'S12U16')
        self.kuk = device('40561430', '25', 'HXE310 KUK')

    def match(self, records):
        found = matching.match_1c(records, [self.s12, self.kuk], serial=lambda d: d.serial_number,
                                  system=lambda d: d.askue_id, model=lambda d: d.model.model_name,
                                  active=lambda d: True)
        return {k: [d.serial_number for d in v] for k, v in found.items()}

    def test_type_decides_which_meter_gets_the_number(self):
        self.assertEqual(self.match({'a': ('40561430', 'S12U16'), 'b': ('83240561430', 'HXE-310 KUK')}),
                         {'a': ['040561430'], 'b': ['40561430']})

    def test_other_system_does_not_get_even_exact_number(self):
        self.kuk.serial_number = '40560187'
        self.assertEqual(self.match({'a': ('40560187', 'S12U16')}), {})

    def test_unknown_type_matches_only_full_number(self):
        self.assertEqual(self.match({'a': ('83240561430', 'ГАММА')}), {})
        self.kuk.serial_number = '70000000'  # и при единственном кандидате по окончанию
        self.assertEqual(self.match({'a': ('83240561430', 'ГАММА')}), {})
        self.assertEqual(self.match({'a': ('040561430', 'ГАММА')})['a'][0], '040561430')

    def test_leading_zero_duplicate_of_same_system_is_left_alone(self):
        main = device('84151086774', '14', 'DDS26D')
        dup = device('084151086774', '14', 'DDS26D', status='inactive')
        found = matching.match_1c(
            {'a': ('84151086774', 'DDS26D'), 'b': ('11151086774', 'DDS26D')}, [main, dup],
            serial=lambda d: d.serial_number, system=lambda d: d.askue_id,
            model=lambda d: d.model.model_name, active=lambda d: d.status == 'active')
        self.assertEqual(found, {'a': [main]})

    def test_two_claimants_for_one_meter_get_nothing(self):
        self.assertEqual(self.match({'a': ('11140561430', 'HXE310 KUK'), 'b': ('22240561430', 'HXE310 KUK')}), {})


class Sync1CTests(TestCase):
    def setUp(self):
        self.base, self.out = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        self.addCleanup(shutil.rmtree, self.out)
        for name in expected_1c_files():
            Region.objects.get_or_create(name=sync_1c_statuses.get_district_key(name))
        for target, value in (('BASE_1C_PATH', self.base), ('EXPORT_DIR', self.out)):
            patcher = mock.patch.object(sync_1c_statuses, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def export(self, serial, type_name):
        path = os.path.join(self.base, '2026-12-01')
        os.makedirs(path)
        for i, name in enumerate(expected_1c_files()):
            row = (serial, type_name) if i == 0 else (f'5{i:07d}', 'ГАММА')
            pd.DataFrame({'заводской №': [row[0]], 'счетчик': [row[1]], 'Категория': ['Бюджет']}).to_excel(
                os.path.join(path, f'{name}.xlsx'), index=False)

    def test_other_type_changes_nothing_and_does_not_deactivate(self):
        meter = device('40560187', '25', 'HXE310 KUK', category='population')
        device('41000000', '18', 'S12U16')  # чтобы тип S12U16 был известен
        Reading.objects.create(device=meter, reading_value=1, direction='aplus',
                               timestamp=timezone.now() - timedelta(days=90))
        self.export('40560187', 'S12U16')
        call_command('sync_1c_statuses', '--apply', stdout=io.StringIO())
        meter.refresh_from_db()
        self.assertEqual((meter.category, meter.status, meter.region), ('population', 'active', None))
        with open(os.path.join(self.out, 'sync_1c_result.json'), encoding='utf-8') as f:
            self.assertEqual(json.load(f)['type_mismatch_count'], 1)

    def test_matching_type_is_applied(self):
        meter = device('40560187', '25', 'HXE310 KUK', category='population')
        self.export('83240560187', 'HXE-310 KUK')
        call_command('sync_1c_statuses', '--apply', stdout=io.StringIO())
        meter.refresh_from_db()
        self.assertEqual(meter.category, 'budget')


    def test_same_number_of_two_producers_in_1c(self):
        kuk = device('61007006', '25', 'HXE110 KUK', category='population')
        sunrise = device('61007006', '26', 'ST12-HW06', category='population')
        for meter in (kuk, sunrise):
            Reading.objects.create(device=meter, reading_value=1, direction='aplus',
                                   timestamp=timezone.now() - timedelta(days=90))
        self.export('61007006', 'HXE-110 KUK')
        path = os.path.join(self.base, '2026-12-01', f'{list(expected_1c_files())[1]}.xlsx')
        pd.DataFrame({'заводской №': ['61007006'], 'счетчик': ['ST-12'], 'Категория': ['Бюджет']}).to_excel(
            path, index=False)
        call_command('sync_1c_statuses', '--apply', stdout=io.StringIO())
        for meter in (kuk, sunrise):
            meter.refresh_from_db()
            self.assertEqual((meter.status, meter.category), ('active', 'budget'), meter.askue_id)
        self.assertNotEqual(kuk.region, sunrise.region)


class DebtorAndIssueTests(TestCase):
    def setUp(self):
        self.s12 = device('040561430', '18', 'S12U16')
        self.kuk = device('40561430', '25', 'HXE310 KUK')

    def test_debtor_is_searched_in_system_named_by_1c(self):
        self.assertEqual(find_debtor_device('40561430', '18'), self.s12)
        self.assertEqual(find_debtor_device('83240561430', '25'), self.kuk)
        self.assertIsNone(find_debtor_device('40561430', '26'))

    def test_debt_of_other_system_is_ignored(self):
        meters = [{'serial_number': '40561430', 'askue_type_id': '25', 'askue_type_str': 'UK'}]
        service = OneCService()
        rows = [{'serial_number': '40561430', 'askue_type_id': '18', 'debt': 900}]
        with mock.patch.object(service, '_db_for', return_value='db'), \
                mock.patch.object(service, '_call', return_value=rows):
            self.assertEqual(service.check_debts('r', meters, unknown=None), {'40561430': None})
            self.assertEqual(service.known_debts('r', meters), {})
        rows.append({'serial_number': '040561430', 'askue_type_id': '25', 'debt': 5})
        with mock.patch.object(service, '_db_for', return_value='db'), \
                mock.patch.object(service, '_call', return_value=rows):
            self.assertEqual(service.check_debts('r', meters), {'40561430': 5.0})

    def test_not_found_issue_is_closed_only_by_meter_of_that_type(self):
        self.s12.delete()
        issue = CompareResult.objects.create(serial_1c='40561430', model_1c='S12U16',
                                             action_type='not_found', status='new')
        device('41000000', '18', 'S12U16')
        call_command('auto_close_issues', stdout=io.StringIO())
        issue.refresh_from_db()
        self.assertEqual(issue.status, 'new')
        s12 = device('040561430', '18', 'S12U16')
        call_command('auto_close_issues', stdout=io.StringIO())
        issue.refresh_from_db()
        self.assertEqual((issue.status, issue.device), ('auto_fixed', s12))


class RelayScopeTests(WorkerBase):
    ASKUE = '18'

    def test_sanxing_new_command_is_not_sent_to_sanxing_old(self):
        Device.objects.filter(pk=self.device.pk).update(api_id='SX')
        self.device.refresh_from_db()
        with mock.patch(f'{MODULE}.SanxingService') as service:
            task = self.make_task()
            self.assertEqual(self.run_task(task), 'retry')
        service.assert_not_called()
        self.assertIn('Неподдерживаемый', task.error_message)
