from django.core.management.base import BaseCommand

from meters import serial_conflicts


class Command(BaseCommand):
    help = 'Пересчитать список приборов со спорными заводскими номерами (им запрещено отключение)'

    def handle(self, *args, **options):
        result = serial_conflicts.refresh()
        for error in result['errors']:
            self.stderr.write(self.style.ERROR(error))
        if not result['folder']:
            self.stderr.write(self.style.WARNING(
                'Полной выгрузки 1С нет или она не читается: прежние записи оставлены без изменений.'))
        self.stdout.write(
            f"Спорных приборов: {result['total']} (добавлено {result['added']}, снято {result['removed']}), "
            f"выгрузка 1С: {result['folder'] or 'не использована'}")
