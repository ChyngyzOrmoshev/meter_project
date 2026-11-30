"""Состояние реле Hexing: самая свежая запись из журнала статусов и общей таблицы событий."""
from datetime import datetime

from django.test import SimpleTestCase

from meters.hexing_service import relay_state_from_rows


class RelayStateFromRowsTests(SimpleTestCase):
    def test_newer_event_wins_over_stale_detail(self):
        # 62000863: в журнале «включено» от 13.12.2025, событие отключения 30.11.2026
        detail = {'TV': datetime(2025, 12, 13, 20, 36), 'RELAY_STATUS': '0'}
        event = {'TV': datetime(2026, 11, 30, 13, 25), 'OPT_TYPE': '1'}
        self.assertEqual(relay_state_from_rows(detail, event), 'off')

    def test_newer_detail_wins_over_old_event(self):
        detail = {'TV': datetime(2026, 11, 30, 14, 0), 'RELAY_STATUS': '0'}
        event = {'TV': datetime(2026, 11, 30, 13, 25), 'OPT_TYPE': '1'}
        self.assertEqual(relay_state_from_rows(detail, event), 'on')

    def test_only_one_source(self):
        self.assertEqual(relay_state_from_rows({'TV': datetime(2026, 1, 1), 'RELAY_STATUS': 1}, None), 'off')
        self.assertEqual(relay_state_from_rows(None, {'TV': datetime(2026, 1, 1), 'OPT_TYPE': '0'}), 'on')

    def test_no_data_or_unknown_code(self):
        self.assertEqual(relay_state_from_rows(None, None), 'unknown')
        self.assertEqual(relay_state_from_rows({'TV': datetime(2026, 1, 1), 'RELAY_STATUS': '7'}, None), 'unknown')
