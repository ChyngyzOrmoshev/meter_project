from django.db.models import Q
from .matching import ROBOT_SYSTEMS
from .models import Device


def find_device(serial_number, model=None):
    """
    Ищет устройство по серийному номеру.
    Сначала точное совпадение.
    Если не найдено — ищет по суффиксу (последние N символов).
    """
    if not serial_number:
        return None
    sn = str(serial_number).strip()

    # 1. Точное совпадение
    qs = Device.objects.filter(status='active', serial_number=sn)
    if model:
        qs = qs.filter(model=model)
    if qs.exists():
        return qs.first()

    # 2. Поиск по суффиксу (если номер в источнике короче)
    candidates = Device.objects.filter(status='active', serial_number__endswith=sn)
    if model:
        candidates = candidates.filter(model=model)
    if candidates.count() == 1:
        return candidates.first()

    return None


def is_sunrise_device(device):
    """Проверяет, относится ли устройство к SunRise."""
    if not device:
        return False
    # По askue_id или api_id
    if device.askue_id == '26':
        return True
    if device.api_id and device.api_id.upper().startswith('SR'):
        return True
    # По префиксам серийного номера
    prefixes = ['0861', '0862', '0863']
    for p in prefixes:
        if device.serial_number.startswith(p):
            return True
    return False

def is_risesun_device(device):
    """Проверяет, относится ли устройство к RiseSun."""
    if not device:
        return False
    if device.askue_id == '24':
        return True
    if device.api_id and device.api_id.upper().startswith('RS'):
        return True
    return False

def get_robot_devices(robot_name, status='active'):
    """
    Устройства системы, которую обслуживает робот. Система прибора - только askue_id:
    api_id у Sanxing_old и Sanxing_new одинаковый (SX).
    """
    system = ROBOT_SYSTEMS.get(robot_name)
    if not system:
        return Device.objects.none()
    return Device.objects.filter(status=status, askue_id=system).select_related('model')
