"""The _README schedule strings in shared/update_schedules.py match the workflows."""
import math
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from scripts.check_market_collection import collection_due
from shared import update_schedules

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / '.github' / 'workflows'
NY = ZoneInfo('America/New_York')
DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']


def crons(workflow):
    """Active crons only: commented-out lines never reach the parsed YAML."""
    doc = yaml.safe_load((WORKFLOWS / workflow).read_text())
    on = doc.get('on', doc.get(True))  # PyYAML reads a bare `on:` key as True
    return [entry['cron'] for entry in on.get('schedule', [])]


def clock(hour, minute):
    return f"{(hour - 1) % 12 + 1}:{minute:02d}{'am' if hour % 24 < 12 else 'pm'}"


def et(cron):
    """New York text for a UTC cron with a day range, shifting the days past midnight.

    '45 3 * * 2-6' -> 'Mon-Fri at 10:45pm EST / 11:45pm EDT';
    '35 4 * * 2-6' -> '11:35pm EST Mon-Fri / 12:35am EDT Tue-Sat';
    an hour range gives 'a-b EST / c-d EDT'.
    """
    minute, hours, _, _, dow = cron.split()
    first, _, last = hours.partition('-')
    ends = [int(first)] + ([int(last)] if last else [])
    day_from, day_to = (int(d) for d in dow.split('-'))
    parts = []
    for offset, zone in ((5, 'EST'), (4, 'EDT')):
        shift = -1 if ends[0] - offset < 0 else 0
        days = f'{DAYS[(day_from + shift) % 7]}-{DAYS[(day_to + shift) % 7]}'
        times = '-'.join(clock(h - offset, int(minute)) for h in ends)
        parts.append((days, f'{times} {zone}'))
    if parts[0][0] == parts[1][0]:
        return f'{parts[0][0]} at {parts[0][1]} / {parts[1][1]}'
    return ' / '.join(f'{times} {days}' for days, times in parts)


def test_et_maps_after_midnight_utc_to_previous_evening():
    assert et('45 3 * * 2-6') == 'Mon-Fri at 10:45pm EST / 11:45pm EDT'
    assert et('35 4 * * 2-6') == '11:35pm EST Mon-Fri / 12:35am EDT Tue-Sat'
    assert et('20 21 * * 1-5') == 'Mon-Fri at 4:20pm EST / 5:20pm EDT'


@pytest.mark.parametrize('workflow, expected, text', [
    ('market-data-close.yml', {'20 21 * * 1-5', '45 3 * * 2-6'}, update_schedules.MARKET_DATA),
    ('earnings-calendar.yml', {'45 3 * * 2-6'}, update_schedules.EARNINGS_CALENDAR),
    ('options-whales.yml', {'15 21 * * 1-5'}, update_schedules.OPTIONS_WHALES),
    ('stock-whales.yml', {'20 13-22 * * 1-5', '30 1 * * 2-6'}, update_schedules.STOCK_WHALES),
])
def test_cron_times_match_text(workflow, expected, text):
    found = crons(workflow)
    assert len(found) == len(set(found)) and set(found) == expected
    for cron in expected:
        assert et(cron) in text


@pytest.mark.parametrize('local, due', [
    ('2026-11-25 07:59', False), ('2026-11-25 08:00', True),
    ('2026-11-25 16:59', True), ('2026-11-25 17:00', False),
    ('2026-07-15 08:00', True), ('2026-07-15 17:00', False),
    ('2026-11-28 12:00', False),
])
def test_market_data_window(local, due):
    now = datetime.strptime(local, '%Y-%m-%d %H:%M').replace(tzinfo=NY)
    assert collection_due(now, {})[0] is due


def test_market_data_interval_is_15_minutes():
    source = (ROOT / 'scheduler' / 'next-run.mjs').read_text()
    factors = re.search(r'\bINTERVAL_MS\s*=\s*([\d\s*_]+?)\s*;', source).group(1).split('*')
    assert math.prod(int(f.replace('_', '')) for f in factors) == 15 * 60 * 1000
    assert 'Every 15 minutes on weekdays, 8:00am-5:00pm ET' in update_schedules.MARKET_DATA


# uses: payloads in the script that each write the schedule
# (fetch_us_major.py writes an ETF snapshot and an index snapshot).
@pytest.mark.parametrize('script, constant, uses', [
    ('impliedvol/fetch_vix_options.py', 'MARKET_DATA', 1),
    ('impliedvol/fetch_major_indices_iv.py', 'MARKET_DATA', 1),
    ('impliedvol/fetch_sector_etfs_iv.py', 'MARKET_DATA', 1),
    ('majorindexes/fetch_us_major.py', 'MARKET_DATA', 2),
    ('meanreversion/fetch_price_vs_ma.py', 'MARKET_DATA', 1),
    ('meanreversion/fetch_ma_spreads.py', 'MARKET_DATA', 1),
    ('earningscalendar/fetch_earnings_calendar.py', 'EARNINGS_CALENDAR', 1),
    ('optionswhales/fetch_options_whales.py', 'OPTIONS_WHALES', 1),
    ('stockwhales/fetch_stock_whales.py', 'STOCK_WHALES', 1),
])
def test_writers_use_their_schedule(script, constant, uses):
    source = (ROOT / script).read_text()
    used = re.findall(r'update_schedules\.([A-Z_]+)', source)
    assert used == [constant] * uses
    assert not re.search(r"""['"]update_(frequency|schedule)['"]\s*:\s*['"f]""", source)
