"""Один номер у разных производителей: поиск предлагает выбор и никого не выбирает молча."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from meters.api_v1 import create_token
from meters.lookup import Finder, producer_systems, row_producer
from meters.management.commands.check_debts_auto_on import Command as AutoOn
from meters.matching import SerialIndex
from meters.models import (Device, Feeder, MeterModel, Reading, ReadingFetchTask, Region, RelayTask, Subscriber,
                           Substation, TransformerSubstation)
from meters.onec_service import OneCService
from meters.views_readings import run_import_background
from meters.views_relay import find_debtor_device, find_relay_device


def make(serial, system, **extra):
    return Device.objects.create(serial_number=serial, askue_id=system, **extra)


class LookupTests(TestCase):
    def setUp(self):
        self.sx = make('40561809', '18')
        self.hx = make('83240561809', '25')

    def both(self, number, **kwargs):
        return {d.id for d in Finder(**kwargs).candidates(number)}

    def test_short_number_offers_both(self):
        self.assertEqual(self.both('40561809'), {self.sx.id, self.hx.id})
        self.assertEqual(self.both('040561809'), {self.sx.id, self.hx.id})
        device, error = Finder().resolve('40561809')
        self.assertIsNone(device)
        self.assertIn('Sanxing_new', error)
        self.assertIn('Hexing KUK', error)

    def test_prefixed_number_does_not_pick_shorter_one_alone(self):
        self.hx.delete()
        device, error = Finder().resolve('83240561809')
        self.assertIsNone(device)
        self.assertIn('Точного номера в базе нет', error)
        self.assertEqual(Finder().resolve('83240561809', 'Sanxing')[0], self.sx)
        self.assertIsNone(find_relay_device('83240561809')[0])
        self.assertEqual(Finder().resolve('040561809')[0], self.sx)  # ведущий ноль не приставка

    def test_full_number_with_prefix_is_exact(self):
        self.assertEqual(self.both('83240561809'), {self.hx.id})
        self.assertEqual(self.both('083240561809'), {self.hx.id})

    def test_preloaded_finder_gives_same_answer(self):
        numbers = ['40561809', '83240561809', '1809', '561809']
        bulk = Finder(numbers)
        for number in numbers:
            self.assertEqual({d.id for d in bulk.candidates(number)}, self.both(number), number)

    def test_producer_narrows(self):
        for name in ('Hexing', 'hexing kuk', '25'):
            self.assertEqual(Finder().resolve('40561809', name)[0], self.hx, name)
        self.assertEqual(Finder().resolve('40561809', 'Sanxing')[0], self.sx)
        self.assertIsNone(Finder().resolve('40561809', 'Star')[0])

    def test_brand_covers_both_systems(self):
        self.assertEqual(producer_systems('Hexing'), {'5', '25'})
        self.assertEqual(producer_systems('Sanxing'), {'18', '22'})
        self.assertEqual(producer_systems('Sanxing_old'), {'22'})
        self.assertEqual(producer_systems('чужой'), set())

    def test_other_tail_is_not_offered(self):
        make('084600005124', '26')
        other = make('084700005124', '26')
        self.assertEqual(self.both('084700005124'), {other.id})

    def test_zero_twins_of_one_system_prefer_as_written(self):
        a, b = make('084151086774', '14'), make('84151086774', '14')
        self.assertEqual(self.both('84151086774'), {b.id})
        self.assertEqual(self.both('084151086774'), {a.id})

    def test_zero_variants_of_different_systems_are_both_offered(self):
        old = make('040561430', '18')
        kuk = make('40561430', '25')
        self.assertEqual(self.both('40561430'), {old.id, kuk.id})

    def test_short_input_is_not_guessed(self):
        self.assertEqual(self.both('1809'), set())
        self.assertEqual(self.both('561809'), {self.sx.id, self.hx.id})

    def test_listed_line(self):
        self.assertIsNone(Finder().resolve_listed('40561809')[0])
        self.assertEqual(Finder().resolve_listed('40561809 Hexing KUK')[0], self.hx)
        self.assertEqual(Finder().resolve_listed('83240561809')[0], self.hx)
        self.assertIn('неизвестный', Finder().resolve_listed('40561809 Хз')[1])
        # массовые операции не угадывают по окончанию номера
        make('086365005946', '26')
        self.assertIsNone(Finder().resolve_listed('65005946')[0])

    def test_row_producer(self):
        self.assertEqual(row_producer({'Номер': '1', ' Производитель ': 'Hexing'}), 'Hexing')
        self.assertEqual(row_producer({'Номер': '1', 'Производитель': None}), '')

    def test_same_raw_number_in_index(self):
        a = Device(id=1, serial_number='40561809', askue_id='18')
        b = Device(id=2, serial_number='40561809', askue_id='25')
        index = SerialIndex([a, b])
        self.assertEqual(index.exact('40561809'), [a, b])
        self.assertIsNone(index.find('40561809'))
        self.assertEqual(index.all_same('40561809'), [a, b])

    def test_debtor_without_system_is_not_guessed(self):
        make('040561430', '18')
        make('40561430', '25')
        self.assertIsNone(find_debtor_device('40561430', None))
        self.assertEqual(find_debtor_device('40561430', '25').askue_id, '25')

    def test_auto_on_batches_split_equal_numbers(self):
        a = Device(serial_number='040561430', askue_id='18')
        b = Device(serial_number='40561430', askue_id='25')
        c = Device(serial_number='11111111', askue_id='25')
        self.assertEqual(AutoOn.batches([a, b, c]), [[a, c], [b]])

    def test_local_debt_is_taken_from_own_system(self):
        other = make('040561430', '18')
        Subscriber.objects.create(device=other, account_number='1', full_name='x', debt=500)
        with mock.patch.object(OneCService, '_db_for', return_value=None):
            debts = OneCService().check_debts('ЖПЭС', [{'serial_number': '040561430', 'askue_type_id': '25'}],
                                              unknown=None)
        self.assertIsNone(debts['040561430'])


class ScreenTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('boss', password='x', is_staff=True, is_superuser=True)
        self.client.force_login(self.user)
        self.region = Region.objects.create(name='01 Манас')
        model = MeterModel.objects.create(model_name='S12U16', catalog_code='1', phases=1)
        self.sx = make('40561809', '18', region=self.region, model=model)
        self.hx = make('83240561809', '25', region=self.region)

    # --- реле ---
    def test_relay_status_returns_choices(self):
        data = self.client.get('/relay-control/api/status/?serial=40561809').json()
        self.assertEqual({c['id'] for c in data['choices']}, {self.sx.id, self.hx.id})
        self.assertNotIn('status', data)

    def test_relay_status_by_id(self):
        data = self.client.get(f'/relay-control/api/status/?device_id={self.sx.id}').json()
        self.assertEqual((data['device']['id'], data['device']['system']), (self.sx.id, 'Sanxing_new'))

    def test_relay_action_never_picks_for_user(self):
        r = self.client.post('/relay-control/api/action/', {'serial': '40561809', 'action': 'on'})
        self.assertEqual(r.status_code, 409)
        self.assertFalse(RelayTask.objects.exists())

    def test_relay_action_by_id(self):
        r = self.client.post('/relay-control/api/action/', {'device_id': self.hx.id, 'action': 'on'})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(RelayTask.objects.get().device, self.hx)

    def test_relay_action_bad_id(self):
        for bad in ('999999', 'abc'):
            r = self.client.post('/relay-control/api/action/', {'device_id': bad, 'serial': '40561809', 'action': 'on'})
            self.assertEqual(r.status_code, 404)
        self.assertFalse(RelayTask.objects.exists())

    def test_relay_bulk_list(self):
        with mock.patch('meters.views_relay.BULK_RESULT_PATH', '/tmp/test_bulk_lookup.json'):
            self.client.post('/relay-control/bulk-start/', {'serials': '40561809', 'action': 'on'})
            self.assertFalse(RelayTask.objects.exists())
            self.client.post('/relay-control/bulk-start/', {'serials': '40561809 Hexing', 'action': 'on'})
        self.assertEqual(RelayTask.objects.get().device, self.hx)

    def test_find_relay_device(self):
        self.assertIn('неоднозначен', find_relay_device('40561809')[1])

    def test_prefixed_number_needs_confirmation_everywhere(self):
        self.hx.delete()
        status = self.client.get('/relay-control/api/status/?serial=83240561809').json()
        self.assertEqual([c['id'] for c in status['choices']], [self.sx.id])
        r = self.client.post('/relay-control/api/action/', {'serial': '83240561809', 'action': 'on'})
        self.assertEqual(r.status_code, 409)
        page = self.client.get('/readings/?serial=83240561809')
        self.assertIsNone(page.context['device'])
        self.assertEqual(len(page.context['choices']), 1)
        self.assertEqual(self.client.post('/readings/fetch/', {'serial_number': '83240561809'}).status_code, 409)
        self.client.post('/bulk-readings/', {'manual_submit': '1', 'date': '2026-12-01',
                                             'readings_text': '83240561809 100'})
        row = {'номер': '83240561809', 'дата': '2026-12-01', 'значение': '7'}
        self.assertEqual(self.excel_import([row])['success'], 0)
        session = self.client.session
        session['import_data'] = [row]
        session.save()
        self.client.post('/import-readings-excel/', {
            'confirm': '1', 'col_serial': 'номер', 'col_timestamp': 'дата', 'col_value': 'значение'})
        self.assertFalse(Reading.objects.exists())
        self.assertFalse(RelayTask.objects.exists())

    # --- показания ---
    def test_readings_page_offers_choice_then_shows_chosen(self):
        r = self.client.get('/readings/?serial=40561809&start_date=2026-01-01')
        self.assertIsNone(r.context['device'])
        self.assertEqual(len(r.context['choices']), 2)
        self.assertContains(r, f'device={self.hx.id}&start_date=2026-01-01')
        r = self.client.get(f'/readings/?serial=40561809&device={self.hx.id}')
        self.assertEqual(r.context['device'], self.hx)
        self.assertEqual(r.context['choices'], [])

    def test_readings_page_ignores_foreign_id(self):
        stranger = make('11111111', '25')
        r = self.client.get(f'/readings/?serial=40561809&device={stranger.id}')
        self.assertIsNone(r.context['device'])

    def test_fetch_needs_choice(self):
        r = self.client.post('/readings/fetch/', {'serial_number': '40561809'})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(len(r.json()['choices']), 2)

    def test_manual_input(self):
        def send(text):
            self.client.post('/bulk-readings/', {'manual_submit': '1', 'date': '2026-12-01', 'readings_text': text})
        send('40561809 100')
        self.assertFalse(Reading.objects.exists())
        send('40561809 100 Hexing')
        self.assertEqual(Reading.objects.get().device, self.hx)

    # --- приборы ---
    def test_delete_by_id(self):
        self.client.post(f'/devices/delete/{self.hx.id}/')
        self.assertEqual(list(Device.objects.all()), [self.sx])

    def test_mass_status(self):
        def send(text):
            self.client.post('/devices/bulk-status/', {'serials': text, 'status': 'repair'})
            return {d.serial_number for d in Device.objects.filter(status='repair')}
        self.assertEqual(send('40561809'), set())
        self.assertEqual(send('40561809 Sanxing'), {'40561809'})

    # --- API ---
    def api(self, url):
        _token, key = create_token(f't{url}')
        return self.client.get(url, HTTP_AUTHORIZATION=f'Bearer {key}')

    def test_api_same_number(self):
        twin = make('40561810', '18')
        other = make('040561810', '25')
        Reading.objects.create(device=twin, timestamp=timezone.now() - timedelta(hours=1),
                               direction='aplus', reading_value=5)
        data = self.api('/api/v1/readings/latest/?serial=40561810').json()
        self.assertEqual(data['items'][0]['system'], 'Sanxing_new')
        self.assertEqual(data['ambiguous'], [])
        self.assertEqual(self.api(f'/api/v1/devices/{other.serial_number}/').json()['system'], 'Hexing KUK')

    def test_api_ambiguous(self):
        # пока номер в базе уникален, повтор изображаем заглушкой запроса
        Reading.objects.create(device=self.sx, timestamp=timezone.now(), direction='aplus', reading_value=5)
        with mock.patch('meters.api_v1.system_filter', lambda request, qs: [self.sx, self.hx_same]):
            self.hx_same = Device(id=self.hx.id, serial_number='40561809', askue_id='25')
            r = self.api('/api/v1/devices/40561809/')
            self.assertEqual(r.status_code, 409)
            data = self.api('/api/v1/readings/latest/?serial=40561809').json()
        self.assertEqual((data['ambiguous'], data['items'], data['not_found']), (['40561809'], [], []))

    def test_api_system_parameter(self):
        self.assertEqual(self.api('/api/v1/devices/40561809/?system=Hexing').status_code, 404)
        self.assertEqual(self.api('/api/v1/devices/40561809/?system=Sanxing').status_code, 200)
        self.assertEqual(self.api('/api/v1/devices/40561809/?system=zzz').status_code, 400)

    # --- остальные массовые операции ---
    def test_mass_category_region_tp(self):
        feeder = Feeder.objects.create(name='Ф', substation=Substation.objects.create(name='ПС', region=self.region))
        tp = TransformerSubstation.objects.create(name='ТП-1', feeder=feeder)
        other = Region.objects.create(name='02 Кок-Арт')
        for url, extra, field, value in (
            ('/devices/bulk-category/', {'category': 'budget'}, 'category', 'budget'),
            ('/bulk-update-region/', {'region_id': other.id}, 'region_id', other.id),
            ('/hierarchy/bulk-assign-tp/', {'tp_id': tp.id}, 'tp_id', tp.id),
        ):
            self.client.post(url, {'serials': '40561809', **extra})
            self.assertFalse(Device.objects.filter(**{field: value}).exists(), url)
            self.client.post(url, {'serials': '40561809 Hexing', **extra})
            self.assertEqual(list(Device.objects.filter(**{field: value})), [self.hx], url)

    # --- опрос по кнопке и Excel ---
    def test_fetch_by_id_uses_chosen_device(self):
        with mock.patch('meters.views_readings.threading.Thread'):
            r = self.client.post('/readings/fetch/', {'device_id': self.hx.id, 'serial_number': '40561809'})
        self.assertEqual(r.status_code, 200)
        task = ReadingFetchTask.objects.get()
        self.assertEqual((task.device, task.serial_number), (self.hx, '83240561809'))

    def excel_import(self, rows):
        session = self.client.session
        session['import_data'] = rows
        session['import_params'] = {'col_serial': 'номер', 'col_timestamp': 'дата', 'col_value': 'значение'}
        session.save()
        run_import_background(session.session_key)
        return self.client.session['import_result']

    def test_background_excel_import(self):
        row = {'номер': '40561809', 'дата': '2026-12-01', 'значение': '7'}
        result = self.excel_import([row])
        self.assertEqual((result['success'], result['error_count']), (0, 1))
        self.assertIn('неоднозначен', result['errors'][0])
        result = self.excel_import([{**row, 'Производитель': 'Hexing'}])
        self.assertEqual(result['success'], 1)
        self.assertEqual(Reading.objects.get().device, self.hx)
        result = self.excel_import([{**row, 'Производитель': 'Хз'}])
        self.assertEqual((result['success'], result['updated'], result['error_count']), (0, 0, 1))

    def test_old_excel_import(self):
        row = {'номер': '40561809', 'дата': '2026-12-01', 'значение': '7'}
        def send(data):
            session = self.client.session
            session['import_data'] = data
            session.save()
            self.client.post('/import-readings-excel/', {
                'confirm': '1', 'col_serial': 'номер', 'col_timestamp': 'дата', 'col_value': 'значение'})
            return list(Reading.objects.all())
        path = reverse('import_readings_excel')
        self.assertTrue(path)
        self.assertEqual(send([row]), [])
        self.assertEqual(send([{**row, 'Производитель': 'Sanxing'}])[0].device, self.sx)


class AutoOnSameNumberTests(TestCase):
    def test_debt_of_one_producer_does_not_switch_on_another(self):
        a, b = make('040561430', '18'), make('40561430', '25')
        calls = []

        class Onec:
            def known_debts(self, region, payload):
                calls.append([m['serial_number'] for m in payload])
                return {m['serial_number']: (0 if m['askue_type_id'] == '18' else 900) for m in payload}

        self.assertEqual(AutoOn().paid_in_1c(Onec(), 'r', [a, b]), [(a, 0)])
        self.assertEqual(len(calls), 2)
