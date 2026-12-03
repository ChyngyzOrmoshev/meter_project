"""
Планировщик синхронизаций.

ВСЕ быстрые роботы идут ЦЕПОЧКОЙ раз в 30 минут — строго последовательно.
Пока один не закончит, следующий не начнётся.
Сверка с 1С (sync_1c_statuses --scheduled) — раз в день, как только 1С выложит полную папку за сегодня:
    проверка стоит в самой команде (12 файлов, маппинг районов), опрос каждые 30 минут с 06:25 до 22:55.
Kaifa (суточные данные, ~20 сек, сервер капризный) — отдельным заданием раз в 2 часа в :50, вне цепочки,
    чтобы его зависание не блокировало быстрые роботы.
Playwright-роботы — каждый в своём слоте, чтобы не мешали друг другу:
    Star        03:00 / 15:00
    Hexing POP  03:30 / 15:30
    Sanxing_new_100A  04:00 / 16:00
    Sanxing_new_5A    04:30 / 16:30
"""
import logging
import time

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.cron import CronTrigger
from django.core.management import call_command
from django.db import close_old_connections
from django.utils import timezone

# Отключаем спам от APScheduler о пропущенных тиках (skipped)
logging.getLogger('apscheduler.executors.default').setLevel(logging.WARNING)
logging.getLogger('apscheduler.scheduler').setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


def run_command(*args, **kwargs):
    close_old_connections()
    label = ' '.join(str(a) for a in args) if args else 'unknown'
    started = time.time()
    logger.info(f'▶️ {label} — start at {timezone.now()}')
    try:
        call_command(*args, **kwargs)
        logger.info(f'✅ {label} — done in {time.time() - started:.1f}s')
    except Exception as e:
        logger.exception(f'❌ {label} — failed after {time.time() - started:.1f}s: {e}')


# Порядок важен: сначала лёгкие, потом тяжёлые
CHAIN = [
    'sync_risesun_api',  # 3 сек
    'sync_inhemeter',
    'sync_mssql',        # 45 сек (cEnergo)
    'sync_hexing',       # 12 сек (Hexing KUK)
    'sync_sanrise',      # 90 сек (SunRise)
    'sync_sanxing',      # 30–60 сек (Sanxing_old, теперь bulk)
]


def run_chain():
    logger.info('=' * 60)
    logger.info('🔁 Chain START')
    t0 = time.time()
    for cmd in CHAIN:
        run_command(cmd, '--once')
    logger.info(f'🔁 Chain DONE in {time.time() - t0:.1f}s')
    logger.info('=' * 60)


def start():
    sched = BlockingScheduler(timezone='Asia/Bishkek')

    # Цепочка — раз в 30 минут, без наложений
    sched.add_job(
        run_chain,
        IntervalTrigger(minutes=30),
        id='fast_chain',
        max_instances=1,
        coalesce=True,
        misfire_grace_time=900,
    )

    # Автозакрытие заявок — каждый час в :10 (между цепочками)
    sched.add_job(
        run_command,
        CronTrigger(minute='10'),
        args=['auto_close_issues'],
        id='auto_close_issues',
        max_instances=1,
        coalesce=True,
    )

    # Проверка оплаты долгов для автовключения (каждые 10 минут)
    sched.add_job(
        run_command,
        IntervalTrigger(minutes=10),
        args=['check_debts_auto_on'],
        id='check_debts_auto_on',
        max_instances=1,
        coalesce=True,
    )

    # Статистика дашборда: «сегодня» каждые 10 минут, длинные периоды раз в час
    # (расчёт за 30 дней занимает десятки секунд, поэтому не в запросе пользователя)
    sched.add_job(
        run_command,
        IntervalTrigger(minutes=10),
        args=['warm_dashboard_cache'],
        id='warm_dashboard_today',
        max_instances=1,
        coalesce=True,
    )
    sched.add_job(
        run_command,
        CronTrigger(minute='20'),
        args=['warm_dashboard_cache', '--all'],
        id='warm_dashboard_all',
        max_instances=1,
        coalesce=True,
    )

    # Сверка с 1С: папка 1c_reports/<сегодня> заполняется утром файл за файлом (06:13–08:09). Команда сама проверяет,
    # что все 12 файлов районов на месте, имена есть в маппинге и файлы дописаны; иначе ждёт следующего опроса.
    # После успешного применения за сегодня повторные запуски пропускаются.
    sched.add_job(
        run_command,
        CronTrigger(hour='6-22', minute='25,55'),
        args=['sync_1c_statuses', '--scheduled'],
        id='sync_1c_statuses',
        max_instances=1,
        coalesce=True,
        misfire_grace_time=1800,
    )

    # Спорные заводские номера (запрет отключения): после изменений в базе и новой выгрузки 1С
    sched.add_job(
        run_command,
        CronTrigger(minute='40'),
        args=['refresh_serial_conflicts'],
        id='refresh_serial_conflicts',
        max_instances=1,
        coalesce=True,
        misfire_grace_time=1800,
    )

    # Kaifa: профиль суточный (запись на 00:00), приборы докладывают в течение дня, поэтому раз в 2 часа
    sched.add_job(
        run_command,
        CronTrigger(hour='*/2', minute='50'),
        args=['sync_kaifa', '--once'],
        id='sync_kaifa',
        max_instances=1,
        coalesce=True,
        misfire_grace_time=1800,
    )

    # Playwright-роботы — каждый в своём слоте, чтобы не мешали друг другу
    # (раньше все 4 стартовали в 03:00 / 15:00 одновременно и роняли Sanxing_new_100A)
    PLAYWRIGHT_JOBS = [
        # (команда,               часы,        минута)
        ('sync_star',            '3,15',      '0'),   # 03:00 / 15:00
        ('sync_hxn',             '3,15',      '30'),  # 03:30 / 15:30
        ('sync_website',         '4,16',      '0'),   # 04:00 / 16:00
        ('sync_website_period1', '4,16',      '30'),  # 04:30 / 16:30
    ]
    for cmd, hour, minute in PLAYWRIGHT_JOBS:
        sched.add_job(
            run_command,
            CronTrigger(hour=hour, minute=minute),
            args=[cmd, '--once', '--verbose'],
            id=cmd,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=1800,
        )


    # Воркер обработки очереди реле (каждую минуту)
    sched.add_job(
        run_command,
        IntervalTrigger(seconds=60),
        args=['process_relay_tasks', '--once'],  # ОБЯЗАТЕЛЬНО передаем --once!
        id='process_relay_tasks',
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    
    logger.info('🚀 Scheduler started with %d jobs', len(sched.get_jobs()))
    for job in sched.get_jobs():
        logger.info(f'   • {job.id:25s} → {job.trigger}')
    sched.start()

    