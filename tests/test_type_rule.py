from datetime import date, time, timedelta

from app.services.character_types import TYPES
from app.services.natal import chart, calendar_data, solar
from app.services.type_rule import classify, report, instructions, fixed_content


def test_catalogue_and_repeatability():
    days = [date(2000,1,1) + timedelta(days=i) for i in range(1000)]
    keys = [classify(d)['key'] for d in days]
    assert set(keys) == set(TYPES)
    assert keys == [classify(d)['key'] for d in days]


def test_detail_does_not_reclassify():
    d = date(2000,1,7)
    a = report(d)
    b = report(d,time(23,59),'大阪府枚方市')
    assert a['key']==b['key']
    assert 'ASC' not in a['chart']['西洋占星術']
    assert 'ASC' in b['chart']['西洋占星術']
    assert '時柱' not in a['chart']['四柱推命']
    assert b['chart']['四柱推命']['時柱']=='甲子'
    assert '大阪' not in instructions(b)
    assert '運勢位置' not in instructions(b)
    assert 'ASC' not in chart(d,time(0),'不明')['西洋占星術']


def test_solar_boundaries():
    d = date(2024,2,4)
    def at(t):
        return calendar_data(d,t,solar(d,t))
    before, after = at(time(17,20)), at(time(17,35))
    assert (before['年柱'],before['月柱'],before['本命星'],before['月命星']) == ('癸卯','乙丑','四緑木星','六白金星')
    assert (after['年柱'],after['月柱'],after['本命星'],after['月命星']) == ('甲辰','丙寅','三碧木星','五黄土星')
    assert 'または' in chart(d)['四柱推命']['年柱']
    assert chart(date(2000,1,7))['四柱推命']['日柱']=='甲子'
    assert chart(date(2024,2,29))['四柱推命']['日柱']=='癸亥'
    assert 'または' in chart(date(2024,3,20))['西洋占星術']['太陽']


def test_override_model_choice():
    for key, item in TYPES.items():
        for raw in ('## 性格の輪郭\n**違うタイプ**\n本文','本文','冒頭\n## 性格の輪郭\n**別の名前**\n本文'):
            assert fixed_content(raw,key)==f'## 性格の輪郭\n**{item.name}**\n本文'
    assert fixed_content('相性',None)=='相性'
