"""How two names of a place are compared, however each of them is written.

"MÜNCHEN" and "Munchen" are one name, and so are الإسكندرية and الاسكندريه, 紐約 and 纽约, ባሕር ዳር and ባህር ዳር, इन्दौर and इंदौर:
people write what their keyboard has. ``data/geo/cities.dat`` holds every name as ``as_compared`` gives it, so whoever
changes something here builds it anew with ``tools/build_geo_db.py``.
"""

import re
import unicodedata
from typing import Dict

#: Marks that make another letter and aren't an accent, by their class in Unicode: カ and ガ; the u of Thai and of Lao.
_NO_ACCENTS = frozenset({0, 8, 103, 118})
#: Within a word: L’Aquila, Xi’an, リオ・デ・ジャネイロ, กรุงเทพฯ
_WITHIN_A_WORD = frozenset("'’‘`´′ʼʻʾʿˈ・ฯ")
#: इन्दौर and इंदौर: the nasal before another consonant, as a letter or as a dot.
_NASAL_BEFORE_A_CONSONANT = re.compile("[ङञणनम]्(?=[क-ह])")

#: One character each, in the older form and as mainland China writes it, with some that only Japan writes.
_OLDER = (
    "爾達馬納亞羅奧薩頓蘭維萊陽貝諾聖魯區東內烏蘇盧賈寧鎮倫凱傑圖庫韋溫門漢龍喬園萬勞茲謝約慶島広賴歐黃賓臺徳長靈灘紐灣蓋齊貢"
    "張錫紹崗麗濟廣邁麥鶴順遼訥関銀寶興頭臨恵貴撫連嶺豊岡車條蘆裏賽費揚關義渓衛荘鹽郷廈蕪莊峽遠竜開済営綏鶏黒呂佈舊農錢國遜徹"
    "軍湯熱鷹晉鄉樂來裡荊營雙錦賀風鬆圍蔵稲巻學橋恆鳳葉華別澤戸瑪倉雲濱縣樹塩亀緬欽愛鴨窩將歷巣豐會無畢懷孫児陸龐諸滿磯鐵"
    "紅發務標臘實櫚饒頂瓊幾県満調當禮邨觀龜齋楓鄭崑運楡煙涼綿瀘鄲滄節瀋謬誇棗銅婁凓盤隴碼観棟詩買靜覇鎌鳩姫進壌環樓劍點塢夢"
    "榮絲覺衞騷鄒濰亜掲楽漣寗懐贛仏勻鉄鷄雞囲砲瓏鴉則橫俁藝狹給額腳淵侖絨壟參爛溝籠篤巖鬥獨繆穀幹捨聲闊線峴宮沢須見間瀬館飯"
    "輪魚鳥戶場辺桜勢勝駒霧鄧蓮総渋沖楊堅鶯飛贊諫縄綾網綠濃滝湊嵐堯鷲鮑養飾鈴釧邊軽護諏諌語許訪藍舎聶聯結紀築発焼氷歳櫻敘掛"
    "強帯嶋對対壢啟員呉叢動鷺鴿鴻鳴鱷騎顏隨閒鍋鄔輕輔軒貫論読設補蕭與聞習繩總緒統紋窪積穂浜瀨澀燒歲帶吳壽圓嶽"
)
_SIMPLIFIED = (
    "尔达马纳亚罗奥萨顿兰维莱阳贝诺圣鲁区东内乌苏卢贾宁镇伦凯杰图库韦温门汉龙乔园万劳兹谢约庆岛广赖欧黄宾台德长灵滩纽湾盖齐贡"
    "张锡绍岗丽济广迈麦鹤顺辽讷关银宝兴头临惠贵抚连岭丰冈车条芦里赛费扬关义溪卫庄盐乡厦芜庄峡远龙开济营绥鸡黑吕布旧农钱国逊彻"
    "军汤热鹰晋乡乐来里荆营双锦贺风松围藏稻卷学桥恒凤叶华别泽户玛仓云滨县树盐龟缅钦爱鸭窝将历巢丰会无毕怀孙儿陆庞诸满矶铁"
    "红发务标腊实榈饶顶琼几县满调当礼村观龟斋枫郑昆运榆烟凉绵泸郸沧节沈谬夸枣铜娄溧盘陇码观栋诗买静霸镰鸠姬进壤环楼剑点坞梦"
    "荣丝觉卫骚邹潍亚揭乐涟宁怀赣佛匀铁鸡鸡围炮珑鸦则横俣艺狭给额脚渊仑绒垄参烂沟笼笃岩斗独缪谷干舍声阔线岘宫泽须见间濑馆饭"
    "轮鱼鸟户场边樱势胜驹雾邓莲总涩冲杨坚莺飞赞谏绳绫网绿浓泷凑岚尧鹫鲍养饰铃钏边轻护诹谏语许访蓝舍聂联结纪筑发烧冰岁樱叙挂"
    "强带岛对对坜启员吴丛动鹭鸽鸿鸣鳄骑颜随闲锅邬轻辅轩贯论读设补萧与闻习绳总绪统纹洼积穗滨濑涩烧岁带吴寿圆岳"
)


def _one_for_another() -> Dict[int, str]:
    """Letters that people write for each other, or that two keyboards have different signs for."""
    same = dict(zip(_OLDER, _SIMPLIFIED, strict=True))
    same.update({"ı": "i", "ł": "l", "ø": "o", "đ": "d", "ð": "d", "ħ": "h", "æ": "ae", "œ": "oe", "þ": "th", "ँ": "ं"})
    same.update({"ى": "ي", "ی": "ي", "ک": "ك", "ة": "ه", "ہ": "ه", "ھ": "ه", "ە": "ه", "ۃ": "ه", "ٱ": "ا", "ـ": ""})
    for hiragana in range(0x3041, 0x3097):
        same[chr(hiragana)] = chr(hiragana + 0x60)
    # Amharic has two or three rows of letters for each of these sounds
    for row, usual in ((0x1210, 0x1200), (0x1280, 0x1200), (0x1220, 0x1230), (0x12D0, 0x12A0), (0x1340, 0x1338)):
        for vowel in range(8):
            same[chr(row + vowel)] = chr(usual + vowel)
    for row in (0x1200, 0x1210, 0x1280, 0x12A0, 0x12D0):
        same[chr(row + 3)] = same.get(chr(row), chr(row))
    return {ord(letter): other for letter, other in same.items()}


_ONE_FOR_ANOTHER = _one_for_another()


def plain(text: str) -> str:
    """Without accents and capitals: Zürich, ZURICH and zurich are one."""
    apart = unicodedata.normalize("NFKD", _NASAL_BEFORE_A_CONSONANT.sub("ं", text))
    kept = "".join(c for c in apart if unicodedata.combining(c) in _NO_ACCENTS)
    return kept.casefold().translate(_ONE_FOR_ANOTHER).strip()


#: "City", written onto the name, and how much of a name has to be left: 广州市 is 广州, 수원시 수원, but 모시 stays.
_CITY = {plain("市"): 2, plain("시"): 4, plain("မြို့"): 2}


def as_compared(name: str, exactly: bool = False) -> str:
    """A name with one space between its words: "Stoke-on-Trent" has three, "L’Aquila" one.

    ``exactly``: with its accents and in its own letters, as it was typed."""
    letters = []
    for c in unicodedata.normalize("NFC", name).casefold() if exactly else plain(name):
        kind = unicodedata.category(c)
        if c in _WITHIN_A_WORD or kind == "Cf":
            continue
        letters.append(c if kind[0] in "LMN" else " ")
    words = " ".join("".join(letters).split())
    for city, least in {} if exactly else _CITY.items():
        if words.endswith(city) and len(words) - len(city) >= least:
            return words[: -len(city)].rstrip()
    return words


#: How much of a word the list's index knows.
_INDEXED = 3


def beginning(word: str) -> str:
    """The first letters of a compared word as the list's index holds them: six hex digits a letter, so the beginning of
    a word is the beginning of its entry, and an index that knows no script has nothing to get wrong."""
    return "".join(f"{ord(letter):06x}" for letter in word[:_INDEXED])


def with_such_words(compared: str) -> str:
    """What the index is asked for a name as it was typed: every word begins like this. The last one may be unfinished."""
    return " ".join(
        f'"{beginning(word)}"' + ("" if len(word) >= _INDEXED else "*") for word in dict.fromkeys(compared.split())
    )


__all__ = ["as_compared", "beginning", "plain", "with_such_words"]
