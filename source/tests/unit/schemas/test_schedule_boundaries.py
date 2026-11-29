import pytest
from pydantic import ValidationError

from source.schemas.pydantic.settings import AdminSettingsUpdateRequest, DayScheduleUpdateItem


@pytest.mark.parametrize('field,value', [('open_time', '24:00'), ('open_time', '24:59'), ('close_time', '24:01'), ('close_time', '24:59')])
def test_schedule_rejects_times_outside_day(field, value):
    with pytest.raises(ValidationError):
        DayScheduleUpdateItem(day=1, **{field: value})


def test_schedule_accepts_midnight_as_end_of_day():
    day = DayScheduleUpdateItem(day=1, open_time='00:00', close_time='24:00')
    assert day.open_time == '00:00'
    assert day.close_time == '24:00'


@pytest.mark.parametrize('opening,closing', [('20:00', '08:00'), ('08:00', '08:00'), ('00:00', '00:00')])
def test_schedule_rejects_empty_or_reversed_daily_intervals(opening, closing):
    with pytest.raises(ValidationError):
        DayScheduleUpdateItem(day=1, open_time=opening, close_time=closing)


def test_schedule_serializes_accepted_times_in_canonical_format():
    day = DayScheduleUpdateItem(day=1, open_time='8:5', close_time='22:0')
    assert day.open_time == '08:05'
    assert day.close_time == '22:00'


def test_schedule_rejects_duplicate_weekdays():
    with pytest.raises(ValidationError):
        AdminSettingsUpdateRequest(schedule=[{'day': 1, 'is_day_off': True}, {'day': 1, 'open_time': '08:00', 'close_time': '22:00'}])
