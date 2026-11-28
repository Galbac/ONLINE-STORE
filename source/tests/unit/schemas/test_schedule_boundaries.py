import pytest
from pydantic import ValidationError

from source.schemas.pydantic.settings import DayScheduleUpdateItem


@pytest.mark.parametrize('field,value', [('open_time', '24:00'), ('open_time', '24:59'), ('close_time', '24:01'), ('close_time', '24:59')])
def test_schedule_rejects_times_outside_day(field, value):
    with pytest.raises(ValidationError):
        DayScheduleUpdateItem(day=1, **{field: value})


def test_schedule_accepts_midnight_as_end_of_day():
    day = DayScheduleUpdateItem(day=1, open_time='00:00', close_time='24:00')
    assert day.open_time == '00:00'
    assert day.close_time == '24:00'
