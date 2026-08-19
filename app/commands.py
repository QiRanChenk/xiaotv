"""语音指令解析。

支持指令示例：
  - 帮我在B站上搜索猫和老鼠 / 在B站搜索XXX / B站搜XXX
  - 帮我搜索电视剧漫长的季节 / 我想看电视剧XXX / 我要看电视剧XXX
  - 帮我搜索电影流浪地球 / 我想看电影XXX
  - 停止投屏 / 关闭投屏 / 退出投屏
"""
import logging
import re
from dataclasses import dataclass

log = logging.getLogger(__name__)

# 动作常量
ACT_BILIBILI = "bilibili"   # B站搜索投屏
ACT_MOVIE = "movie"         # MoonTV 电影
ACT_SERIES = "series"       # MoonTV 电视剧
ACT_STOP = "stop"           # 停止投屏
ACT_SWITCH = "switch"       # 切换播放源
ACT_RESUME = "resume"       # 继续播放上次的
ACT_EPISODE = "episode"     # 指定集数（带片名）
ACT_EPISODE_ONLY = "episode_only"  # 只报集数（当前剧换集）
ACT_NEXT_EP = "next_ep"     # 下一集
ACT_PREV_EP = "prev_ep"     # 上一集


@dataclass
class Command:
    action: str
    keyword: str = ""
    episode: int = 0          # 仅集数相关动作使用（从 1 开始）


_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def cn2int(s: str) -> int:
    """中文数字转 int：五→5, 十二→12, 二十→20, 三十五→35, 一百零二→102"""
    s = s.strip()
    if s.isdigit():
        return int(s)
    total = 0
    section = 0
    if "百" in s:
        left, _, s = s.partition("百")
        total += (_CN_DIGITS.get(left, 1) if left else 1) * 100
    if "十" in s:
        left, _, right = s.partition("十")
        section += (_CN_DIGITS.get(left, 1) if left else 1) * 10
        s = right
    elif len(s) == 1 and s != "零" and total > 0:
        # 一百二 → 120（口语省略“十”，百位后的单个数字按十位算）
        section += _CN_DIGITS.get(s, 0) * 10
        s = ""
    for ch in s:  # 剩余逐位相加（零二→2，五→5）
        section += _CN_DIGITS.get(ch, 0)
    return total + section


# 句尾语气词/标点清理
_TRAILING = re.compile(r"[。！？!?,，、\s]+$")
_TRAILING_MODAL = re.compile(r"(?:吧|呀|啊|呢|哦|哈)+$")


def _clean(keyword: str) -> str:
    kw = _TRAILING.sub("", keyword.strip())
    kw = _TRAILING_MODAL.sub("", kw)
    return kw.strip()


_BILI_KW = re.compile(
    r"(?:在|用|上)?\s*(?:B站|bilibili|BILI|哔哩哔哩|哔站)\s*(?:上面|上|里面|里)?\s*"
    r"(?:搜索|搜一下|搜|找一下|找|查一下|查)\s*[:：]?\s*(?P<kw>.+?)$",
    re.IGNORECASE,
)

# “在B站上看猫和老鼠” 这类无“搜”字的句式
_BILI_WATCH = re.compile(
    r"(?:在|用)\s*(?:B站|bilibili|哔哩哔哩)\s*(?:上面|上)?\s*(?:看|播放|放)\s*(?P<kw>.+?)$",
    re.IGNORECASE,
)

# 兜底：“我想看XXX/我要看XXX/想看XXX”且不含电影/电视剧 → B站
# （小爱音箱自带资源都是音频，“看”的需求一律去B站）
_WATCH = re.compile(
    r"(?:我想看|我要看|我想?看|想看|给我看|帮我看)\s*(?:一个|一部|一下|个|部|下)?\s*(?P<kw>.+?)$"
)

_MOVIE = re.compile(
    r"(?:搜索|搜一下|搜|我想看|我要看|想看|帮我找|找|播放|放)\s*(?:一部|一个|个|一下|部)?\s*"
    r"电影\s*[:：]?\s*(?P<kw>.+?)$"
)

_SERIES = re.compile(
    r"(?:搜索|搜一下|搜|我想看|我要看|想看|帮我找|找|播放|放)\s*(?:一部|一个|个|一下|部)?\s*"
    r"(?:电视剧|连续剧|剧集|电视连续剧)\s*[:：]?\s*(?P<kw>.+?)$"
)

_STOP = re.compile(r"(?:停止|停下|停下来|关闭|关掉|退出|取消)\s*(?:投屏|电视播放|播放电视)")

# 切换播放源：更改播放源 / 换个源 / 下一个源 / 切换线路 / 换条线路 …
_SWITCH = re.compile(
    r"(?:更改|更换|切换|换一?个?|换个|下一个?|下个)\s*(?:播放|视频|片|条)?\s*(?:源|线路)"
)

# 续播：继续播放 / 接着看 / 继续播放上次的电视剧 …
_RESUME = re.compile(r"(?:继续|接着|续播)\s*(?:播放|看|追剧)")

# 集数片段
_EP_NUM = r"(?P<ep>[\d零一二三四五六七八九十百千万两]+)"

# 带片名指定集数：放电视剧漫长的季节第五集 / 我想看电视剧琅琊榜第3集
_EP_WITH_KW = re.compile(
    r"(?:电视剧|连续剧|剧集|电视连续剧)\s*[:：]?\s*(?P<kw>.+?)\s*第\s*" + _EP_NUM + r"\s*集"
)

# 仅集数：第十二集 / 放第三集 / 我想看第五集
_EP_ONLY = re.compile(r"^(?:播放|放|看|来|我想看|我要看)?\s*第\s*" + _EP_NUM + r"\s*集$")

# 上一集/下一集
_NEXT_EP = re.compile(r"^(?:播放|放|看|来)?\s*(?:下一集|下集)$")
_PREV_EP = re.compile(r"^(?:播放|放|看|来)?\s*(?:上一集|上集)$")


def parse(text: str) -> Command | None:
    """把一条语音文本解析成指令；无法识别返回 None。"""
    if not text:
        return None
    q = text.strip()
    if not q:
        return None

    m = _STOP.search(q)
    if m:
        return Command(ACT_STOP)

    m = _SWITCH.search(q)
    if m:
        return Command(ACT_SWITCH)

    if _NEXT_EP.search(q):
        return Command(ACT_NEXT_EP)
    if _PREV_EP.search(q):
        return Command(ACT_PREV_EP)

    m = _RESUME.search(q)
    if m:
        return Command(ACT_RESUME)

    # 带片名的指定集数（需先于普通电视剧规则匹配）
    m = _EP_WITH_KW.search(q)
    if m:
        kw = _clean(m.group("kw"))
        ep = cn2int(m.group("ep"))
        if kw and ep > 0:
            return Command(ACT_EPISODE, kw, ep)

    m = _EP_ONLY.search(q)
    if m:
        ep = cn2int(m.group("ep"))
        if ep > 0:
            return Command(ACT_EPISODE_ONLY, "", ep)

    m = _BILI_KW.search(q)
    if m:
        kw = _clean(m.group("kw"))
        if kw:
            return Command(ACT_BILIBILI, kw)

    m = _BILI_WATCH.search(q)
    if m:
        kw = _clean(m.group("kw"))
        if kw:
            return Command(ACT_BILIBILI, kw)

    m = _MOVIE.search(q)
    if m:
        kw = _clean(m.group("kw"))
        if kw:
            return Command(ACT_MOVIE, kw)

    m = _SERIES.search(q)
    if m:
        kw = _clean(m.group("kw"))
        if kw:
            return Command(ACT_SERIES, kw)

    # 兜底：不带电影/电视剧的“我想看XXX”一律按 B站处理
    m = _WATCH.search(q)
    if m:
        kw = _clean(m.group("kw"))
        if kw and "电影" not in kw and "电视剧" not in kw:
            return Command(ACT_BILIBILI, kw)

    return None
