"""
Спорные заводские номера: разные счётчики с одинаковыми последними 8 цифрами
(S12U16 «40561430» и HXE-310 «83240561430»). Сопоставление с 1С по такому номеру ненадёжно,
долг может оказаться чужим, поэтому отключать эти приборы нельзя.

Прибор спорный, если с его последними 8 цифрами есть два разных номера в выгрузке 1С
или два прибора в базе. Список пересчитывается командой refresh_serial_conflicts.
"""
from collections import defaultdict

from django.db import transaction

from . import analysis_1c
from .management.commands import sync_1c_statuses
from .matching import db_type_systems, number_of
from .models import Device, Region, SerialConflict
from .region_mapping import check_folder

TAIL_LEN = 8
# Файлы выгрузки не должны меняться это время: недописанный файл «потерял» бы часть номеров
SETTLE_SEC = 300
REASON_MAX = 500
SHOWN = 4  # сколько номеров перечислять в причине


def tail_of(serial):
    norm = sync_1c_statuses.norm_serial(serial)
    return norm[-TAIL_LEN:] if len(norm) >= TAIL_LEN else None


def _listing(items):
    text = ', '.join(items[:SHOWN])
    return f'{text} и ещё {len(items) - SHOWN}' if len(items) > SHOWN else text


def find_conflicts(records_1c, db_rows):
    """
    records_1c - из analysis_1c.read_1c_folder, db_rows - [(id, номер)].
    Возвращает {id прибора: причина}.
    """
    one_c = defaultdict(list)
    for key, (district, raw, model, _category, _account) in records_1c.items():
        norm = number_of(key)
        if len(norm) >= TAIL_LEN:
            one_c[norm[-TAIL_LEN:]].append(f'{raw} ({district}, {model or "тип не указан"})')

    db = defaultdict(list)
    for device_id, serial in db_rows:
        tail = tail_of(serial)
        if tail:
            db[tail].append((device_id, str(serial).strip()))

    result = {}
    for tail, devices in db.items():
        in_1c = sorted(one_c.get(tail, []))
        if len(in_1c) < 2 and len(devices) < 2:
            continue
        parts = []
        if len(in_1c) >= 2:
            parts.append(f'в 1С: {_listing(in_1c)}')
        if len(devices) >= 2:
            parts.append(f'в базе: {_listing(sorted(s for _id, s in devices))}')
        reason = '; '.join(parts)[:REASON_MAX]
        for device_id, _serial in devices:
            result[device_id] = reason
    return result


def mark_new(device, others):
    """
    Новый или переименованный прибор с теми же последними 8 цифрами, что у другого: запрет
    отключения ставится сразу, не дожидаясь часового пересчёта.
    """
    tail = tail_of(device.serial_number)
    group = [d for d in others if d.id != device.id and tail and tail_of(d.serial_number) == tail]
    if not group:
        return
    group.append(device)
    reason = f'в базе: {_listing(sorted(d.serial_number for d in group))}'[:REASON_MAX]
    for item in group:
        SerialConflict.objects.get_or_create(device=item, defaults={'reason': reason})


def latest_full_folder(base_path):
    """Последняя полная и дописанная выгрузка 1С или None."""
    db_names = list(Region.objects.values_list('name', flat=True))
    for name, complete in analysis_1c.available_folders(base_path):
        if complete and check_folder(base_path, name, db_names, settle_sec=SETTLE_SEC)[0]:
            return name
    return None


def refresh(base_path=None):
    """
    Пересчитывает таблицу спорных приборов. Если выгрузку 1С прочитать не удалось, прежние
    записи не снимаются и не меняются: добавляются только новые совпадения внутри базы.
    """
    base_path = base_path or sync_1c_statuses.BASE_1C_PATH
    folder = latest_full_folder(base_path)
    records, errors = {}, []
    if folder:
        records, _duplicates, errors = analysis_1c.read_1c_folder(f'{base_path}/{folder}', db_type_systems())
    from_1c = bool(records) and not errors

    conflicts = find_conflicts(records if from_1c else {},
                               Device.objects.values_list('id', 'serial_number').iterator())

    with transaction.atomic():
        existing = {c.device_id: c for c in SerialConflict.objects.select_for_update()}
        new = [SerialConflict(device_id=i, reason=r) for i, r in conflicts.items() if i not in existing]
        SerialConflict.objects.bulk_create(new, batch_size=500)
        removed = 0
        if from_1c:
            for device_id, item in existing.items():
                if device_id in conflicts and item.reason != conflicts[device_id]:
                    item.reason = conflicts[device_id]
                    item.save(update_fields=['reason', 'updated_at'])
            gone = [i for i in existing if i not in conflicts]
            removed = len(gone)
            SerialConflict.objects.filter(device_id__in=gone).delete()

    return {'folder': folder if from_1c else None, 'errors': errors,
            'total': SerialConflict.objects.count(), 'added': len(new), 'removed': removed}
