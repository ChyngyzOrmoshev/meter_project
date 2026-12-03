"""Спорные заводские номера (одинаковые последние 8 цифр): определение и запрет отключения."""
import io
import os
import shutil
import tempfile
import time
from unittest import mock

import pandas as pd

from meters import serial_conflicts
from meters.management.commands.process_relay_tasks import Command
from meters.models import Device, Region, RelayTask, SerialConflict
from meters.region_mapping import expected_1c_files
from meters.tests.test_relay_views import (
    ACTION, BULK_START, MASS_CREATE, MASS_SUBS, STATUS, RelayViewsBase, local_time,
)

MODULE = 'meters.management.commands.process_relay_tasks'


def record(raw, district='01 Манас', model='S12U16'):
    return raw.lstrip('0'), (district, raw, model, 'Бытовые', '1')


class FindConflictsTests(RelayViewsBase):
    def test_two_numbers_in_1c_block_the_only_device(self):
        records = dict([record('40561430'), record('83240561430', '02 Кок-Арт', 'HXE-310 KUK')])
        found = serial_conflicts.find_conflicts(records, [(1, '40561430'), (2, '70000111')])
        self.assertEqual(list(found), [1])
        self.assertIn('83240561430', found[1])
        self.assertIn('02 Кок-Арт', found[1])

    def test_two_devices_in_db_are_both_blocked_without_1c(self):
        found = serial_conflicts.find_conflicts({}, [(1, '040561430'), (2, '40561430'), (3, '83240561430')])
        self.assertEqual(sorted(found), [1, 2, 3])

    def test_single_and_short_numbers_are_not_conflicts(self):
        records = dict([record('40561430'), record('1234567'), record('01234567')])
        rows = [(1, '40561430'), (2, '1234567'), (3, '01234567'), (4, '61002510')]
        self.assertEqual(serial_conflicts.find_conflicts(records, rows), {})


class RefreshTests(RelayViewsBase):
    def setUp(self):
        super().setUp()
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        for name in expected_1c_files():
            Region.objects.get_or_create(name=serial_conflicts.analysis_1c.display_name(name))
        self.device = Device.objects.create(serial_number='40561430')

    def export(self, folder, serials, age=3600):
        path = os.path.join(self.base, folder)
        os.makedirs(path, exist_ok=True)
        for i, name in enumerate(expected_1c_files()):
            rows = serials if i == 0 else [f'5{i:07d}']
            file = os.path.join(path, f'{name}.xlsx')
            pd.DataFrame({'заводской №': rows, 'счетчик': ['S12U16'] * len(rows),
                          'Категория': ['Бытовые'] * len(rows)}).to_excel(file, index=False)
            stamp = time.time() - age
            os.utime(file, (stamp, stamp))

    def conflicted(self):
        return set(SerialConflict.objects.values_list('device__serial_number', flat=True))

    def test_adds_and_removes_by_latest_full_export(self):
        self.export('2026-12-01', ['40561430', '83240561430'])
        result = serial_conflicts.refresh(self.base)
        self.assertEqual((result['folder'], result['added']), ('2026-12-01', 1))
        self.assertEqual(self.conflicted(), {'40561430'})

        self.export('2026-12-02', ['40561430'])
        self.assertEqual(serial_conflicts.refresh(self.base)['removed'], 1)
        self.assertEqual(self.conflicted(), set())

    def test_without_export_nothing_is_removed(self):
        SerialConflict.objects.create(device=self.device, reason='старое')
        Device.objects.create(serial_number='070000222')
        Device.objects.create(serial_number='70000222')
        result = serial_conflicts.refresh(self.base)  # выгрузок нет
        self.assertEqual((result['folder'], result['removed']), (None, 0))
        self.assertEqual(self.conflicted(), {'40561430', '070000222', '70000222'})
        self.assertEqual(SerialConflict.objects.get(device=self.device).reason, 'старое')

    def test_unreadable_file_keeps_old_records(self):
        SerialConflict.objects.create(device=self.device, reason='старое')
        self.export('2026-12-01', ['40561430'])
        broken = os.path.join(self.base, '2026-12-01', f'{expected_1c_files()[1]}.xlsx')
        with open(broken, 'w') as f:
            f.write('не excel')
        os.utime(broken, (time.time() - 3600,) * 2)
        result = serial_conflicts.refresh(self.base)
        self.assertIsNone(result['folder'])
        self.assertTrue(result['errors'])
        self.assertEqual(self.conflicted(), {'40561430'})

    def test_export_still_being_written_is_not_used(self):
        self.export('2026-12-01', ['40561430', '83240561430'])
        self.export('2026-12-02', ['40561430'], age=0)
        self.assertEqual(serial_conflicts.refresh(self.base)['folder'], '2026-12-01')
        self.assertEqual(self.conflicted(), {'40561430'})


class ConflictBlocksOffTests(RelayViewsBase):
    def setUp(self):
        super().setUp()
        self.bad = Device.objects.create(serial_number='40561430', region=self.suzak)
        SerialConflict.objects.create(device=self.bad, reason='в 1С: 40561430, 83240561430')

    def test_single_off_is_rejected_but_on_is_allowed(self):
        c = self.client_for(self.admin)
        r = c.post(ACTION, {'action': 'off', 'serial': '40561430'})
        self.assertEqual(r.status_code, 409)
        self.assertIn('83240561430', r.json()['error'])
        self.assertEqual(RelayTask.objects.count(), 0)
        self.assertEqual(c.post(ACTION, {'action': 'on', 'serial': '40561430'}).status_code, 200)

    def test_status_tells_why_off_is_blocked(self):
        c = self.client_for(self.admin)
        self.assertIn('спорный', c.get(STATUS, {'serial': '40561430'}).json()['device']['off_blocked'])
        self.assertIsNone(c.get(STATUS, {'serial': '61002510'}).json()['device']['off_blocked'])

    def test_mass_create_skips_and_keeps_pending_on(self):
        waiting_on = self.task(self.bad, 'on', minutes=30)
        data = self.client_for(self.admin).post(MASS_CREATE, {
            'action': 'off', 'scheduled_at': local_time(90),
            'device_ids[]': [self.own.id, self.bad.id]}).json()
        self.assertEqual((data['count_tasks'], data['skipped_conflict']), (1, ['40561430']))
        self.assertIn('спорные', data['message'])
        self.assertFalse(RelayTask.objects.filter(device=self.bad, action='off').exists())
        waiting_on.refresh_from_db()
        self.assertEqual(waiting_on.status, 'pending')

    def test_mass_create_on_is_not_blocked(self):
        data = self.client_for(self.admin).post(MASS_CREATE, {
            'action': 'on', 'scheduled_at': local_time(90), 'device_ids[]': [self.bad.id]}).json()
        self.assertEqual(data['count_tasks'], 1)

    def test_mass_subscribers_flags_conflict(self):
        debtors = [{'serial_number': s, 'account_number': '1', 'full_name': 'А', 'debt': 900}
                   for s in ('40561430', '61002510')]
        with mock.patch('meters.onec_service.OneCService.get_debtors', return_value=debtors):
            found = self.client_for(self.admin).get(
                MASS_SUBS, {'region': '03 Сузак', 'min_debt': '500'}).json()['found']
        flags = {i['serial']: bool(i['conflict']) for i in found}
        self.assertEqual(flags, {'40561430': True, '61002510': False})

    def test_bulk_list_rejects_off(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch('meters.views_relay.BULK_RESULT_PATH', os.path.join(tmp, 'r.json')):
            data = self.client_for(self.admin).post(
                BULK_START, {'action': 'off', 'serials': '40561430'}).json()
        self.assertEqual(data['errors_count'], 1)
        self.assertEqual(RelayTask.objects.count(), 0)

    def run_worker(self, task):
        result = Command(stdout=io.StringIO(), stderr=io.StringIO())._execute_task_safe(task)
        task.refresh_from_db()
        return result['status']

    def test_worker_cancels_off_even_manual_without_sending(self):
        task = self.task(self.bad, 'off', status='processing')
        task.manual = True
        with mock.patch.object(Command, '_execute_relay_command') as send, \
                mock.patch.object(Command, '_cancel_if_debt_paid') as debt:
            self.assertEqual(self.run_worker(task), 'cancelled')
        send.assert_not_called()
        debt.assert_not_called()
        self.assertIn('спорный', task.error_message)

    def test_worker_sends_on_and_checks_already_sent_off(self):
        on = self.task(self.bad, 'on', status='processing')
        sent = self.task(self.bad, 'off', status='processing', payload='{"a": 1}')
        with mock.patch.object(Command, '_execute_relay_command', return_value='done') as send:
            self.assertEqual(self.run_worker(on), 'success')
            self.assertEqual(self.run_worker(sent), 'success')
        self.assertEqual(send.call_count, 2)
