"""
Поиск прибора по номеру, который ввёл человек (экраны, списки, Excel, API).

Разные производители могут выпустить счётчики с одним номером («40561809» Sanxing и
«83240561809» Hexing), поэтому по номеру находится список приборов: если их несколько,
никто не выбирается молча, пользователь указывает нужный.

Номера из внешних систем (роботы, 1С) ищутся иначе, через matching.py: там система известна.
"""
from collections import defaultdict

from django.db.models import Q

from .matching import BRANDS, MIN_TAIL, same_number
from .models import Device

# Короче этого неполный номер не угадывается (только совпадение целиком)
MIN_SHORT = 5
# Больше стольких вариантов не предлагаем: номер надо уточнить
MAX_CHOICES = 20

SYSTEM_NAMES = {
    '5': 'Hexing POP', '6': 'Inhemeter', '14': 'Star', '18': 'Sanxing_new', '22': 'Sanxing_old',
    '23': 'Энергомера', '24': 'RiseSun', '25': 'Hexing KUK', '26': 'SunRise', '30': 'Kaifa',
}
# Как ещё пишут производителя в списках и файлах
ALIASES = {'cenergo': '23', 'энергомера': '23', 'energomera': '23'}

PRODUCER_COLUMNS = ('производитель', 'система', 'producer', 'system')


def system_name(device):
    return SYSTEM_NAMES.get(str(device.askue_id or ''), 'система не указана')


def brand_of(device):
    system = str(device.askue_id or '')
    return BRANDS.get(system) or SYSTEM_NAMES.get(system) or system


def _fold(text):
    return ''.join(c for c in str(text or '').lower() if c.isalnum())


def producer_systems(text):
    """
    askue_id, которые подходят под названный производитель: система («Hexing KUK», «25»)
    или завод целиком («Hexing»). Пустое множество - название неизвестно.
    """
    wanted = _fold(text)
    if not wanted:
        return set()
    if wanted in SYSTEM_NAMES:
        return {wanted}
    exact = {a for a, name in SYSTEM_NAMES.items() if _fold(name) == wanted}
    if wanted in ALIASES:
        exact.add(ALIASES[wanted])
    return exact | {a for a, brand in BRANDS.items() if _fold(brand) == wanted}


def split_line(line):
    """Строка списка: «номер» или «номер производитель»."""
    parts = str(line or '').split(maxsplit=1)
    if not parts:
        return '', ''
    return parts[0], parts[1].strip() if len(parts) > 1 else ''


def row_producer(row):
    """Производитель из строки Excel, если в файле есть такая колонка."""
    for column, value in row.items():
        if str(column).strip().lower() in PRODUCER_COLUMNS and value is not None and str(value).strip().lower() != 'nan':
            return str(value).strip()
    return ''


def describe(device):
    return {
        'id': device.id,
        'serial': device.serial_number,
        'system': system_name(device),
        'model': device.model.model_name if device.model else '—',
        'region': device.region.name if device.region else '—',
        'status': device.get_status_display(),
    }


def listing(devices):
    shown = [f'{d.serial_number} ({system_name(d)})' for d in devices[:5]]
    more = f' и ещё {len(devices) - 5}' if len(devices) > 5 else ''
    return ', '.join(shown) + more


def _key(serial):
    return str(serial or '').strip().lstrip('0')


def _pick(raw, devices):
    """Из приборов с похожими номерами - те, кого мог иметь в виду человек, написавший raw."""
    key = _key(raw)
    exact = [d for d in devices if d.serial_number == raw or (key and _key(d.serial_number) == key)]
    if len(key) < MIN_SHORT:
        found = exact
    elif len(key) > MIN_TAIL and exact:
        # номер набран полностью, с приставкой: короткие номера других приборов не предлагаем
        found = exact
    else:
        found = exact + [d for d in devices if d not in exact and same_number(key, _key(d.serial_number))]
        if not found and len(key) < MIN_TAIL:
            found = [d for d in devices if _key(d.serial_number).endswith(key)]

    # «084151086774» и «84151086774» одной системы: если один записан ровно как введено, берём его
    written = {(d.askue_id, _key(d.serial_number)) for d in found if d.serial_number == raw}
    found = [d for d in found
             if d.serial_number == raw or (d.askue_id, _key(d.serial_number)) not in written]
    return sorted(found, key=lambda d: (d.serial_number != raw, d.serial_number, d.id))


def single(number, found, producer=''):
    """
    Прибор, который можно взять без вопроса, или None. Номер, набранный с приставкой, не выбирает
    сам прибор с более коротким номером: «83240561809» (Hexing) может оказаться чужим
    «40561809» (Sanxing), поэтому нужно подтверждение или производитель.
    """
    if len(found) != 1:
        return None
    typed, stored = _key(number), _key(found[0].serial_number)
    if len(typed) > MIN_TAIL and len(stored) < len(typed) and not producer_systems(producer):
        return None
    return found[0]


class Finder:
    """
    Поиск по одному или многим номерам. Для списка номеров приборы читаются из базы один раз
    (поиск по окончанию номера не использует индекс, по запросу на строку это слишком долго).
    """

    def __init__(self, numbers=None, queryset=None):
        base = queryset if queryset is not None else Device.objects.all()
        self.queryset = base.select_related('model', 'region')
        self.buckets = None
        if numbers is not None:
            self._preload(numbers)

    @staticmethod
    def _bucket(key):
        return key[-MIN_TAIL:] if len(key) >= MIN_TAIL else key

    def _preload(self, numbers):
        wanted = {self._bucket(_key(n)) for n in numbers if _key(n)}
        long = {w for w in wanted if len(w) == MIN_TAIL}
        short = {w for w in wanted if MIN_SHORT <= len(w) < MIN_TAIL}
        exact = wanted - long - short
        ids = defaultdict(set)
        for device_id, serial in self.queryset.values_list('id', 'serial_number').iterator():
            key = _key(serial)
            tail = key[-MIN_TAIL:].zfill(MIN_TAIL)
            if tail in long:
                ids[tail].add(device_id)
            for part in short:
                if key.endswith(part):
                    ids[part].add(device_id)
            if key in exact:
                ids[key].add(device_id)
        every = [i for group in ids.values() for i in group]
        devices = {}
        for start in range(0, len(every), 1000):
            devices.update({d.id: d for d in self.queryset.filter(id__in=every[start:start + 1000])})
        self.buckets = {bucket: [devices[i] for i in group if i in devices] for bucket, group in ids.items()}

    def _similar(self, raw):
        key = _key(raw)
        if self.buckets is not None:
            return self.buckets.get(self._bucket(key), [])
        condition = Q(serial_number=raw)
        if len(key) >= MIN_SHORT:
            condition |= Q(serial_number__endswith=self._bucket(key))
        elif key:
            condition |= Q(serial_number__in=[key, raw.zfill(len(raw) + 1)])
        return list(self.queryset.filter(condition)[:500])

    def candidates(self, number, producer=''):
        raw = str(number or '').strip()
        if not raw:
            return []
        found = _pick(raw, self._similar(raw))
        systems = producer_systems(producer)
        return [d for d in found if str(d.askue_id or '') in systems] if systems else found

    def resolve(self, number, producer=''):
        """(прибор, None) или (None, причина). Несколько подходящих приборов никого не выбирают."""
        found = self.candidates(number, producer)
        device = single(number, found, producer)
        if device:
            return device, None
        if not found:
            return None, 'Счетчик не найден в базе'
        if len(found) == 1:
            return None, (f'Точного номера в базе нет, похожий: {listing(found)}. '
                          'Укажите производителя или номер как в базе')
        return None, (f'Номер неоднозначен, подходят: {listing(found)}. '
                      'Укажите производителя или полный номер')

    def resolve_listed(self, line):
        """
        Строка массовой операции («номер [производитель]»). Без производителя номер должен быть
        записан в базе ровно так: массовые изменения не угадывают прибор по окончанию номера.
        """
        number, producer = split_line(line)
        if producer and not producer_systems(producer):
            return None, f'неизвестный производитель «{producer}»'
        device, error = self.resolve(number, producer)
        if device and not producer and device.serial_number != number:
            return None, 'Счетчик не найден в базе'
        return device, error


def same_producer(a, b):
    """Системы одного производителя. Если система неизвестна, считаем, что может быть тот же."""
    a, b = str(a or ''), str(b or '')
    return not a or not b or BRANDS.get(a, a) == BRANDS.get(b, b)


class Registry:
    """
    Свободен ли номер для регистрации: внутри производителя он один (ведущие нули и приставка
    не отличие: «83140510121» и «40510121»), у разных производителей может повторяться.
    """

    def __init__(self, numbers=None):
        self.finder = Finder(numbers)

    def similar(self, serial):
        """Приборы с теми же последними 8 цифрами (любого производителя)."""
        return self.finder._similar(str(serial).strip())

    def taken(self, serial, askue_id, exclude_id=None):
        """Прибор того же производителя, занимающий номер, или None."""
        raw = str(serial).strip()
        key = _key(raw)
        for d in self.similar(raw):
            if d.id != exclude_id and same_producer(askue_id, d.askue_id) and (
                    d.serial_number == raw or (key and same_number(key, _key(d.serial_number)))):
                return d
        return None

    def add(self, device):
        """Учесть только что созданный прибор в заранее прочитанном списке."""
        if self.finder.buckets is not None:
            bucket = self.finder._bucket(_key(device.serial_number))
            self.finder.buckets.setdefault(bucket, []).append(device)


def taken_text(device):
    return f'у этого производителя номер уже занят: {listing([device])}'


def finder_for_lines(lines, queryset=None):
    return Finder([split_line(line)[0] for line in lines], queryset)
