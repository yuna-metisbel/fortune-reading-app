"""Hoshizu's editorial v1 rubric. Never use a generation, transit or account ID as a tie breaker."""
from datetime import time
import json
import re

from .character_types import TYPES
from .natal import solar, day_index, SIGNS, STEMS, BRANCHES, STARS, calendar_data, chart
from .numerology import calculate_life_path
from .rokusei import calculate_rokusei

VERSION = '星図16/v1'
FAMILIES = ('人をつなぐ','物事を読み解く','感性で描く','未来を動かす')
STYLES = ('本質を捉える','つながりを見つける','小さく形にする','全体を整える')
# Explicit mapping so catalogue display order changes cannot alter historical assignments.
KEYS = (
    ('listener','weaver','lantern','mediator'),
    ('thinker','detective','builder','writer'),
    ('artist','musician','observer','inventor'),
    ('explorer','leader','starter','gardener'),
)
# Each reference votes once per axis. The first three are weighted equally.
SUN = ((3,2),(1,3),(0,1),(0,0),(2,0),(1,2),(0,3),(1,0),(3,1),(3,3),(2,1),(2,2))
DAY = ((3,0),(0,1),(3,1),(2,0),(1,3),(0,2),(1,2),(2,3),(1,1),(2,0))
PATH = {1:(3,0),2:(0,3),3:(2,1),4:(1,2),5:(3,2),6:(0,2),7:(1,0),
        8:(3,3),9:(0,1),11:(2,0),22:(1,3),33:(0,1)}
NINE = ((0,0),(0,2),(3,2),(0,1),(3,3),(1,3),(2,1),(1,2),(2,0))
SIX = {'土星人':(1,3),'金星人':(3,1),'火星人':(2,0),
       '天王星人':(0,1),'木星人':(1,2),'水星人':(3,0)}
MONTH_STYLE = (0,3,2,1,3,0,1,2,2,0,3,1)


def classify(d):
    lon = solar(d,time(12))
    c = calendar_data(d,None,lon)
    di = day_index(d)
    sign = int(lon//30)
    num = calculate_life_path(d.year,d.month,d.day)['life_path']
    star = calculate_rokusei(d.year,d.month,d.day)['star']
    month = BRANCHES.index(c['月柱'][1])
    votes = [
        ('日主 '+STEMS[di%10], DAY[di%10], 2),
        ('太陽 '+SIGNS[sign]+'座', SUN[sign], 2),
        ('数秘 '+str(num), PATH[num], 2),
        ('本命星 '+c['本命星'], NINE[STARS.index(c['本命星'])], 1),
        (star, SIX[star], 1),
        ('月支 '+BRANCHES[month], (None,MONTH_STYLE[month]), 1),
    ]
    def winner(axis):
        ranks = [pair[axis] for _,pair,_ in votes if pair[axis] is not None]
        scores = [sum(w for _,pair,w in votes if pair[axis]==i) for i in range(4)]
        return max(ranks,key=lambda i:scores[i])  # first contributing row wins a tie
    f,s = winner(0),winner(1)
    return {'key':KEYS[f][s], 'family':FAMILIES[f], 'style':STYLES[s],
            'votes':[(label,weight,axis==f,style==s) for label,(axis,style),weight in votes]}


def report(d,clock=None,place=None):
    result = classify(d)
    result['chart'] = chart(d,clock,place)
    result['timed'] = clock is not None
    return result


def instructions(result):
    item = TYPES[result['key']]
    return (VERSION + '\n固定タイプ：' + item.name + '（' + result['family'] + '・' + result['style']
            + '）\n特徴：' + item.lead + '。' + item.gift.split('｜')[0]
            + '\n算出値（日本標準時・日界0時）：' + json.dumps(result['chart'],ensure_ascii=False)
            + '\n出生時刻：' + ('指定あり' if result['timed'] else '不明。時柱・ASCを推定しない'))


def fixed_content(content, key):
    if not key:
        return content
    # The server owns the first heading and badge, including malformed or missing AI headings.
    first = re.split(r'(?m)^##\s*性格の輪郭[^\n]*\n',content,maxsplit=1)[-1].lstrip()
    first = re.sub(r'^\*\*[^\n]*?\*\*[ \t]*', '', first, count=1).lstrip()
    return '## 性格の輪郭\n**'+TYPES[key].name+'**\n'+first
