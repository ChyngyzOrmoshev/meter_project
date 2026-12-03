"""
Единые правила «чей это счётчик».

У прибора есть своя система учёта (Device.askue_id). Данные другой системы (показания, сведения
из 1С, долг, команды) к нему не применяются, даже если заводские номера похожи.

Номера считаются совпадающими, если они равны без ведущих нулей или один является окончанием
другого (не короче 8 цифр). Одних одинаковых последних 8 цифр мало: «084600005124» и
«084700005124» - разные счётчики. Если по окончанию подходит несколько приборов, не выбирается никто.
"""
import re
from collections import defaultdict

import pandas as pd

MIN_TAIL = 8
NO_TYPE = 'Не указан'

# Робот -> система (askue_id), данные которой он приносит
ROBOT_SYSTEMS = {
    'Hexing_POP': '5',
    'Inhemeter': '6',
    'Star': '14',
    'Sanxing_new_100A': '18',
    'Sanxing_new_5A': '18',
    'Sanxing_old': '22',
    'cEnergo': '23',
    'RiseSun': '24',
    'Hexing_KUK': '25',
    'SunRise': '26',
    'Kaifa': '30',
}

# Системы одного производителя: номер внутри него должен быть один
BRANDS = {'5': 'Hexing', '25': 'Hexing', '18': 'Sanxing', '22': 'Sanxing'}

# Кириллические буквы, которые в названиях типов набирают вместо латинских («СЕ-308»)
_TO_LATIN = str.maketrans('АВСЕНКМОРТХ', 'ABCEHKMOPTX')
_TO_CYRILLIC = str.maketrans('ABCEHKMOPTX', 'АВСЕНКМОРТХ')


def norm_serial(s):
    """Номер без ведущих нулей; пустой - '0'."""
    if pd.isna(s) or str(s).strip() == '':
        return '0'
    s = str(s).strip()
    if s.isdigit():
        return s.lstrip('0') or '0'
    try:
        return str(int(float(s.replace(',', '.'))))
    except (ValueError, OverflowError):
        digits = re.sub(r'\D', '', s)
        return digits.lstrip('0') or '0'


def type_family(name):
    """
    Единое название типа ПУ для сравнения 1С и базы. В 1С и в базе один тип пишут по-разному
    («СЕ-308» / «CE308-S34.746», «ST-12» / «ST12-HW06», «DTZY217» / «DTZY-217 CT»), а исполнения
    CT и KUK 1С не различает, поэтому они объединяются.
    """
    s = str(name or '').upper().translate(_TO_LATIN)
    s = re.sub(r'\s+', '', s)
    if not s or s == 'NAN':
        return NO_TYPE
    s = re.sub(r'380B$', '', s)
    s = s.replace('KUK', '').replace('-', '').replace('"', '').replace(',', '.')
    s = re.sub(r'CT(/VT)?$', '', s)
    s = s.replace('P12SO1', 'P12S01')
    match = re.match(r'(CE\d{3}|ST12|ST34|ST3C)', s)
    if match:
        return match.group(1)
    # русское название («СЭТ4ТМ», «Гамма»): всё кириллицей, чтобы не смешивать алфавиты
    if re.search('[А-ЯЁ]', s):
        s = s.translate(_TO_CYRILLIC)
    return s or NO_TYPE


def same_number(a, b):
    """Один и тот же номер, записанный по-разному (a и b - результат norm_serial)."""
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    if len(long) < MIN_TAIL:
        return False
    if len(short) >= MIN_TAIL:
        return long.endswith(short)
    return long[-MIN_TAIL:] == short.zfill(MIN_TAIL)


class SerialIndex:
    """Поиск приборов по номеру из внешнего источника."""

    def __init__(self, items, serial=lambda item: item.serial_number):
        self.serial = serial
        self.by_raw, self.by_norm, self.by_tail = defaultdict(list), defaultdict(list), defaultdict(list)
        for item in items:
            raw = str(serial(item)).strip()
            norm = norm_serial(raw)
            self.by_raw[raw].append(item)
            self.by_norm[norm].append((norm, item))
            if len(norm) >= MIN_TAIL:
                self.by_tail[norm[-MIN_TAIL:]].append((norm, item))

    def exact(self, number):
        """Совпадение целиком (точное, иначе без ведущих нулей)."""
        raw = str(number).strip()
        if raw in self.by_raw:
            return list(self.by_raw[raw])
        return [item for _norm, item in self.by_norm.get(norm_serial(raw), [])]

    def all_same(self, number):
        """Все записи одного номера: «как есть» первой, затем отличающиеся ведущими нулями."""
        raw = str(number).strip()
        found = list(self.by_raw.get(raw, []))
        return found + [item for _norm, item in self.by_norm.get(norm_serial(raw), []) if item not in found]

    def by_ending(self, number):
        """Приборы, чей номер длиннее или короче искомого, но совпадает по окончанию."""
        norm = norm_serial(number)
        return [item for item in self.same_tail(number) if same_number(norm, norm_serial(self.serial(item)))]

    def same_tail(self, number):
        """Приборы с теми же последними 8 цифрами, но другим номером целиком."""
        norm = norm_serial(number)
        if norm == '0':
            return []
        return [item for other, item in self.by_tail.get(norm[-MIN_TAIL:].zfill(MIN_TAIL), []) if other != norm]

    def find(self, number, ending=True):
        """Единственный подходящий прибор или None (неоднозначный номер никого не выбирает)."""
        raw = str(number).strip()
        found = self.exact(raw)
        if not found and ending:
            found = self.by_ending(raw)
        return found[0] if len(found) == 1 else None


class RobotIndex(SerialIndex):
    """
    Приборы одной системы для робота. В поиске участвуют приборы с любым статусом (иначе данные
    неактивного счётчика уехали бы к похожему активному), но возвращаются только активные.
    """

    def find(self, number, ending=True):
        raw = str(number).strip()
        found = self.exact(raw)
        if len(found) > 1:  # дубли с ведущим нулём внутри одной системы: берём действующий
            found = [d for d in found if d.status == 'active']
        elif not found and ending:
            found = self.by_ending(raw)
        device = found[0] if len(found) == 1 else None
        return device if device is not None and device.status == 'active' else None


def robot_index(robot_name):
    from .models import Device
    return RobotIndex(Device.objects.filter(askue_id=ROBOT_SYSTEMS[robot_name])
                      .only('id', 'serial_number', 'status', 'askue_id'))


class TypeSystems:
    """В какой системе может быть счётчик такого типа (по моделям приборов нашей базы)."""

    def __init__(self, model_system_pairs):
        self.family, self.kuk = defaultdict(set), defaultdict(set)
        for model, system in model_system_pairs:
            if not model or not system:
                continue
            family = type_family(model)
            self.family[family].add(str(system))
            if self._is_kuk(model):
                self.kuk[family].add(str(system))

    @staticmethod
    def _is_kuk(name):
        return 'KUK' in str(name or '').upper().translate(_TO_LATIN)

    def allowed(self, type_name):
        """Множество систем или None, если по названию типа систему не определить."""
        family = type_family(type_name)
        if family == NO_TYPE or family not in self.family:
            return None
        if self._is_kuk(type_name) and self.kuk.get(family):
            return self.kuk[family]
        return self.family[family]


def match_1c(records, devices, serial, system, model, active):
    """
    Сопоставляет номера выгрузки 1С с приборами с учётом типа счётчика.

    records: {ключ: (номер как в 1С, тип)}; devices: список объектов; остальное - функции от прибора.
    Возвращает {ключ: [приборы]} (только найденные). Прибор не той системы не подходит даже при
    точном совпадении номера. По последним 8 цифрам: ровно один свободный прибор, на который не
    претендует другой номер 1С; тип должен быть известен.
    """
    types = TypeSystems((model(d), system(d)) for d in devices)
    index = SerialIndex(devices, serial)
    result, claimed = {}, set()

    def fits(device, allowed):
        return allowed is None or str(system(device)) in allowed

    allowed_by_key = {key: types.allowed(type_name) for key, (_raw, type_name) in records.items()}
    for key, (raw, _type) in records.items():
        # «040561430» и «40561430» могут быть счётчиками разных систем: решает тип. Если подходит
        # запись «как есть», берётся только она: дубль с ведущим нулём той же системы не трогаем
        same = [d for d in index.all_same(raw) if fits(d, allowed_by_key[key])]
        if same:
            as_written = [d for d in index.by_raw.get(str(raw).strip(), []) if d in same]
            result[key] = as_written or same
            claimed.update(id(d) for d in same)  # дубль не должен достаться другому номеру

    wanted, claims = {}, defaultdict(int)
    for key, (raw, _type) in records.items():
        allowed = allowed_by_key[key]
        if key in result or allowed is None:
            continue
        # в 1С номера пишут с другими первыми цифрами («914151079767» = «084151079767»), поэтому здесь
        # достаточно последних 8: от чужого счётчика защищают тип и единственность претендента
        found = [d for d in index.same_tail(raw) if id(d) not in claimed and fits(d, allowed)]
        if len(found) > 1:
            found = [d for d in found if active(d)]
        if len(found) == 1:
            wanted[key] = found[0]
            claims[id(found[0])] += 1
    for key, device in wanted.items():
        if claims[id(device)] == 1:
            result[key] = [device]
    return result


def key_1c(records, number, type_name, type_of, types):
    """
    Ключ строки выгрузки 1С: (ключ, новая ли это запись). Обычно ключ - сам номер. Если под
    номером уже есть строка с типом другого производителя, это другой счётчик: ключ (номер, 2…).
    Без types или при неизвестном типе повтор номера считается той же записью.
    """
    def producers(name):
        systems = types.allowed(name) if types else None
        return {BRANDS.get(s, s) for s in systems} if systems else None

    mine, key, n = producers(type_name), number, 1
    while key in records:
        theirs = producers(type_of(records[key]))
        if not (mine and theirs and not mine & theirs):
            return key, False
        n += 1
        key = (number, n)
    return key, True


def number_of(key):
    """Номер из ключа записи 1С."""
    return key[0] if isinstance(key, tuple) else key


def db_type_systems():
    from .models import Device
    return TypeSystems(Device.objects.values_list('model__model_name', 'askue_id').distinct())
