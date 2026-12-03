"""Фильтр «Производитель»: Sanxing разделён на Sanxing_new (SX:18) и Sanxing_old (SX:22)."""
from django.contrib.auth.models import User
from django.test import Client, TestCase

from meters.models import Device, MeterModel
from meters.views import apply_producer_filter, producer_options


class ProducerFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        def model(code, name, type_str, type_id):
            return MeterModel.objects.create(catalog_code=code, model_name=name, digit_capacity='6', phases=1,
                                             device_type_str=type_str, device_type_id=type_id)
        cls.sx_new = model('N1', 'SX-NEW', 'SX', '18')
        cls.sx_old = model('O1', 'SX-OLD', 'SX', '22')
        cls.em = model('E1', 'EM-1', 'EM', '23')
        Device.objects.create(serial_number='NEW001', model=cls.sx_new)
        Device.objects.create(serial_number='OLD001', model=cls.sx_old)
        Device.objects.create(serial_number='EM001', model=cls.em)

    def serials(self, value):
        return sorted(apply_producer_filter(Device.objects.all(), value).values_list('serial_number', flat=True))

    # --- список вариантов ---

    def test_sanxing_is_split_in_options(self):
        options = {value: display for display, value, _sel in producer_options()}
        self.assertEqual(options['SX:18'], 'Sanxing_new')
        self.assertEqual(options['SX:22'], 'Sanxing_old')
        self.assertNotIn('SX', options)
        self.assertEqual(options['EM'], 'Energomera')

    def test_selected_flag(self):
        selected = [value for _d, value, sel in producer_options('SX:22') if sel]
        self.assertEqual(selected, ['SX:22'])

    # --- применение фильтра ---

    def test_filter_new_and_old(self):
        self.assertEqual(self.serials('SX:18'), ['NEW001'])
        self.assertEqual(self.serials('SX:22'), ['OLD001'])

    def test_old_link_with_plain_code_covers_both(self):
        self.assertEqual(self.serials('SX'), ['NEW001', 'OLD001'])

    def test_other_producer_and_empty(self):
        self.assertEqual(self.serials('EM'), ['EM001'])
        self.assertEqual(self.serials(''), ['EM001', 'NEW001', 'OLD001'])

    # --- страницы ---

    def test_pages_show_split_options_and_filter(self):
        client = Client()
        client.force_login(User.objects.create_user('adm', password='x', is_staff=True, is_superuser=True))
        for url in ('/devices/', '/missing-readings/', '/readings-with/', '/reports/device-types/'):
            html = client.get(url).content.decode()
            self.assertIn('value="SX:18"', html, url)
            self.assertIn('value="SX:22"', html, url)
            self.assertIn('Sanxing_new', html, url)
            self.assertIn('Sanxing_old', html, url)
            self.assertNotIn('Sanxing (unknown)', html, url)
        html = client.get('/devices/', {'producer': 'SX:22'}).content.decode()
        self.assertIn('OLD001', html)
        self.assertNotIn('NEW001', html)
        self.assertNotIn('EM001', html)
