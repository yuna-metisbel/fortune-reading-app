"""Hoshizu v1. Calendar day in JST, civil midnight, tropical longitudes."""
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from math import atan2, cos, degrees, radians, sin, tan
import re

import astronomy as astro
from .numerology import calculate_life_path
from .rokusei import calculate_rokusei

SIGNS = '牡羊 牡牛 双子 蟹 獅子 乙女 天秤 蠍 射手 山羊 水瓶 魚'.split()
STEMS = '甲乙丙丁戊己庚辛壬癸'
BRANCHES = '子丑寅卯辰巳午未申酉戌亥'
ELEMENTS = '木火土金水'
STARS = '一白水星 二黒土星 三碧木星 四緑木星 五黄土星 六白金星 七赤金星 八白土星 九紫火星'.split()
PLANETS = {'水星': astro.Body.Mercury, '金星': astro.Body.Venus,
           '火星': astro.Body.Mars, '木星': astro.Body.Jupiter, '土星': astro.Body.Saturn}


def moment(d, clock):
    utc = datetime.combine(d, clock) - timedelta(hours=9)
    return astro.Time.Make(utc.year, utc.month, utc.day, utc.hour, utc.minute, utc.second)


def solar(d, clock):
    return astro.SunPosition(moment(d, clock)).elon % 360


def day_index(d):
    return (d - date(2000, 1, 7)).days % 60  # 甲子


def calendar_data(d, clock, longitude):
    # 寅月 begins at solar longitude 315°. The year changes at the same instant.
    m = int((longitude - 315) % 360 // 30)
    y = d.year - int(d.month <= 2 and m >= 10)
    yi = (y - 4) % 60
    di = day_index(d)
    pairs = [(yi % 10, yi % 12), ((2 * yi + 2 + m) % 10, (m + 2) % 12),
             (di % 10, di % 12)]
    if clock is not None:
        branch = (clock.hour + 1) // 2 % 12
        pairs.append(((di * 2 + branch) % 10, branch))
    year_star = (10 - y) % 9
    month_star = (7 + 3 * (year_star % 3) - m) % 9
    values = {label: STEMS[s] + BRANCHES[b]
              for label, (s, b) in zip(('年柱','月柱','日柱','時柱'), pairs)}
    values['日主'] = STEMS[di % 10] + '（' + '陽陰'[di%2] + ELEMENTS[di%10//2] + '）'
    gods = '比肩 劫財 食神 傷官 偏財 正財 偏官 正官 偏印 印綬'.split()
    values['通変星'] = '・'.join(
        label + gods[((s//2 - di//2) % 5)*2 + (s-di)%2]
        for label, (s, _) in zip('年月日時', pairs) if label != '日')
    elements = ''.join(ELEMENTS[s//2] + '水土木木土火火土金金土水'[b] for s,b in pairs)
    values['五行の内訳'] = ' '.join(f'{e}{elements.count(e)}' for e in ELEMENTS)
    values['本命星'], values['月命星'] = STARS[year_star], STARS[month_star]
    return values


@lru_cache(maxsize=1)
def cities():
    # Only unambiguous Japanese city names. No address or birth data sent out.
    from geonamescache import GeonamesCache
    out = {}
    for city in GeonamesCache().get_cities().values():
        if city['countrycode'] != 'JP':
            continue
        for name in city['alternatenames']:
            if re.fullmatch('[一-龥ぁ-んァ-ヶ々ー]+市', name):
                out.setdefault(name, set()).add((city['latitude'], city['longitude']))
    return out


def coordinates(place):
    name = re.sub(r'\s+', '', place or '')
    if name in ('東京','東京都','東京23区'):
        return (35.6895,139.69171)
    name = re.sub(r'^(北海道|東京都|大阪府|京都府|.{2,3}県)', '', name)
    if not name:
        return None
    matches = cities().get(name if name.endswith('市') else name+'市', set())
    return next(iter(matches)) if len(matches)==1 else None


def ascendant(t, lat, lon):
    theta = radians(15 * astro.SiderealTime(t) + lon)
    eps = radians(23.439291 - 0.0130042 * t.tt / 36525)
    return degrees(atan2(cos(theta), -sin(theta)*cos(eps)-tan(radians(lat))*sin(eps))) % 360


def positions(t):
    return {'太陽': astro.SunPosition(t).elon, '月': astro.EclipticGeoMoon(t).lon,
            **{name: astro.Ecliptic(astro.GeoVector(body,t,True)).elon
               for name,body in PLANETS.items()}}


def aspects(pos):
    hits = []
    for i, (a,x) in enumerate(pos.items()):
        for b,y in list(pos.items())[:i]:
            separation = abs((x-y+180)%360-180)
            for angle in (0,60,90,120,180):
                delta = abs(separation-angle)
                if delta <= 5:
                    hits.append((delta,f'{b}と{a} {angle}°（差{delta:.1f}°）'))
    return '、'.join(label for _,label in sorted(hits)[:4])


def chart(d, clock=None, place=None):
    clocks = [clock] if clock is not None else [time.min, time(12), time(23,59,59)]
    planets = [positions(moment(d,c)) for c in clocks]
    if clock is not None and (coords := coordinates(place)):
        planets[0]['ASC'] = ascendant(moment(d,clock),*coords)
    calendars = [calendar_data(d,clock,p['太陽']) for p in planets]
    western = {k: ' または '.join(dict.fromkeys(SIGNS[int(p[k]%360//30)]+'座' for p in planets))
               for k in planets[0]}
    if clock is not None and (angles := aspects(planets[0])):
        western['主なアスペクト'] = angles
    pillars = {k: ' または '.join(dict.fromkeys(row[k] for row in calendars)) for k in calendars[0]}
    nine = {k:pillars.pop(k) for k in ('本命星','月命星')}
    args = d.year,d.month,d.day
    return {'西洋占星術':western, '四柱推命':pillars, '九星気学':nine,
            '数秘術':{'ライフパス':calculate_life_path(*args)['description']},
            '六星占術':{'運命星':calculate_rokusei(*args)['star_full']}}
