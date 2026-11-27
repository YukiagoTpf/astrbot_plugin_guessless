import asyncio
import math
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field
from functools import wraps

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

from .core import audio, cards, commands, geo, geomatch, kline, members, seiyuu, teacher
from .core.answer import candidates, is_correct
from .core.bank import Bank
from .core.blind import BLIND
from .core.commands import squash
from .core.lines import LINES, say
from .core.store import load_json, save_json

# 题型 -> 开题指令，也是卡片标题；排行榜指令去掉开头的「猜」。盲猜系列（不给图，每猜一个回一行对比）见 core/blind
MODES = {
    "game": "猜游戏", "anime": "猜动画", "anisong": "听歌猜番", "pokemon": "猜宝可梦", "mecha": "猜萝卜",
    "vtuber": "猜Vtuber", "wow": "猜魔兽地图", "member": "猜群友", "teacher": "猜老师", "seiyuu": "猜声优", "geo": "猜地点", "country": "猜国家",
    "jpgeo": "猜日本地点", "geomatch": "猜地点匹配", "jpgeomatch": "猜日本地点匹配",
    "kline": "猜K线", **{cat: b.command for cat, b in BLIND.items()},
}
BOARDS = {cat: name.removeprefix("猜") + "排行榜" for cat, name in MODES.items()}
OFFLINE = {"country", "isaacdle", "member"}  # 暂时下线的题型：开题和排行榜都只回一句，不出题、不播报
RECENT = 200  # 每个题型记最近出过的这么多道，出题时避开（Bank.pick）
USED = 1000  # 一组有几道题的（猜地点一国几个全景），记最近出过的这么多道题，组里挑最久没出的（Bank.pick）
GRID = {"game", "anime", "pokemon", "mecha", "vtuber", "wow"}  # 九宫格逐格揭开的题型
# 按「说的是哪一个」判对错的题型（地点类之外）：机体名互相包含（「自由高达」和「强袭自由高达」），不能按一大段算对；
# Vtuber 的名字也常互相包含；魔兽地图也是（东、西瘟疫之地）；群友按 @、QQ 号、名片认人；老师、声优的名字也常互相包含
# 英文拼词必须说全，不能用 is_correct 的子串规则（unhappy 不能算 happy）。
BY_KEY = {"mecha", "mechadle", "vtuber", "wow", "member", "teacher", "seiyuu", "enword", "jpword"}
GEO_ALIASES = {"猜街景"}
JPGEO_ALIASES = {"猜日本街景"}
GEOMATCH_ALIASES = {"地点匹配", "猜街景匹配", "街景匹配", "地点连连看", "街景连连看"}
JPGEOMATCH_ALIASES = {"日本地点匹配", "猜日本街景匹配", "日本街景匹配", "日本地点连连看", "日本连连看", "猜都道府县匹配", "都道府县匹配"}
MATCH = {"geomatch", "jpgeomatch"}  # 匹配题：四张街景按图号说字母，见 core/geomatch.py；两国的（geomatch.PAIRS）每人答一次
VTUBER_ALIASES = {"猜vtuber", "猜VTuber", "猜V", "猜v"}
VTUBER_BOARD_ALIASES = {"vtuber排行榜", "VTuber排行榜", "V排行榜"}
KLINE_ALIASES = {"猜k线"}
WOW_ALIASES = {"猜魔兽", "猜魔兽世界", "猜wow", "猜WOW", "魔兽图寻"}
WOW_BOARD_ALIASES = {"魔兽排行榜"}
TEACHER_ALIASES = {"猜女优", "猜AV女优", "猜av女优", "猜AV", "猜av"}
SEIYUU_ALIASES = {"猜女声优", "猜日本女声优", "猜日本声优", "猜声優", "猜CV", "猜cv"}
KLINE_BOARD_ALIASES = {"k线排行榜"}
ALL_BOARDS_ALIASES = {"战斗力榜", "总排行榜"}  # 管理员提前发整点排行榜，指令本身是「排行榜」
COMMANDS = (
    set(MODES.values()) | set(BOARDS.values()) | {"暂停", "重新开始", "排行榜", "宵禁", "取消宵禁", "恢复宵禁"} | GEO_ALIASES | JPGEO_ALIASES
    | VTUBER_ALIASES | VTUBER_BOARD_ALIASES | KLINE_ALIASES | KLINE_BOARD_ALIASES | WOW_ALIASES | WOW_BOARD_ALIASES | TEACHER_ALIASES
    | SEIYUU_ALIASES | GEOMATCH_ALIASES | JPGEOMATCH_ALIASES
    | ALL_BOARDS_ALIASES
    | {a for b in BLIND.values() for a in b.aliases}
)
# AstrBot 的指令只认原样的写法，@bot 说「猜 k 线」「盲猜 日本地点」这种带空格、大小写不对的，先按这张表认，
# 再交给 core/commands.py 按关键词、像不像认：squash 过的说法 -> (动作, 题型)
LOOSE = {
    **{squash(b): ("board", cat) for cat, b in BOARDS.items()},
    **{squash(a): ("board", cat) for cat, names in (
        ("vtuber", VTUBER_BOARD_ALIASES), ("kline", KLINE_BOARD_ALIASES), ("wow", WOW_BOARD_ALIASES),
    ) for a in names},
    **{squash(m): ("start", cat) for cat, m in MODES.items()},
    **{squash(a): ("start", cat) for cat, names in (
        ("geo", GEO_ALIASES), ("jpgeo", JPGEO_ALIASES), ("geomatch", GEOMATCH_ALIASES), ("jpgeomatch", JPGEOMATCH_ALIASES),
        ("vtuber", VTUBER_ALIASES), ("kline", KLINE_ALIASES),
        ("wow", WOW_ALIASES), ("teacher", TEACHER_ALIASES), ("seiyuu", SEIYUU_ALIASES),
        *((cat, b.aliases) for cat, b in BLIND.items()),
    ) for a in names},
    "排行榜": ("boards", ""), **{squash(a): ("boards", "") for a in ALL_BOARDS_ALIASES},
    "暂停": ("pause", ""), "重新开始": ("resume", ""),
}
# 认不出时拿来比像不像、给建议的说法（只用正式的名字）
SUGGEST = {
    **{name: ("start", cat) for cat, name in MODES.items() if cat not in OFFLINE},
    **{name: ("board", cat) for cat, name in BOARDS.items() if cat not in OFFLINE},
    "排行榜": ("boards", ""), "帮助": ("help", ""),
}
# 有题在进行时，@bot 说的话带这些字才当指令认，不然当答案（「@bot 宝可梦」可能是在答题）
COMMANDISH = re.compile(r"猜|榜|排行|排名|帮助|菜单|指令|玩法|暂停|恢复|继续|重新开始")
NUM = r"\d{1,3}|[零〇一二两三四五六七八九十]{1,3}"  # 阿拉伯数字或中文数字，见 commands.number
# 管理员加题：「增加 3 题」「加题」「再加三道题」「多开 5 题」，不说几道是 1 道
ADD_QUOTA = rf"^\s*再?(?:增加|加|多加|添加|多开|多给|放开)\s*({NUM})?\s*(?:道|个)?\s*题\s*(?:吧|呗|啊|呀|!|！)?\s*$"
# @bot 说「猜xx」「盲猜xx」「听歌猜xx」但没有这个题型时回一句
UNKNOWN_MODE = re.compile(r"^(?:盲猜|听歌猜|猜)\S{1,12}$")
AT_TEXT = re.compile(r"\s*@[^@]*?\(\d+\)\s*")  # message_str 里 @ 别人的部分：「 @名片(QQ号) 」
HOUR = 3600
WOW_MIN_LIGHT = 45  # 猜魔兽地图的题图平均亮度（0–255）低于这个就换一张
BOARD_TOP = 5  # 整点排行榜每个题型列前几名


def active_user(fn):
    """所有消息入口共用：冷却中静默退出，不阻止其他插件处理。"""
    @wraps(fn)
    async def guarded(self, event, *args, **kwargs):
        if self._jpword_cooling(event):
            return
        async for result in fn(self, event, *args, **kwargs):
            yield result
    return guarded


@dataclass
class Round:
    category: str
    umo: str
    entry: dict | None = None
    image: object = None
    reveal: object = None  # 答案卡用的图，没有就用 image
    hints: list = field(default_factory=list)  # 这道题按顺序给的提示，一般就是 entry["hints"]
    cands: set = field(default_factory=set)
    order: list = field(default_factory=list)  # 九宫格揭开顺序，开题时按图片排（cards.reveal_order）
    shown: int = 1
    deadline: float = 0.0
    endless: bool = False  # 特殊文字题不限时，重启仍按作废收尾
    level: int = 0  # 猜日语的实际出题档位
    opener: str = ""  # 等级按开题人选，答对时按实际答题人升档
    solo: str = ""  # 替换局只认开题人的局内消息
    solo_name: str = ""
    followup: str = ""  # 替换局答对后自动续开的原本请求的题型
    swapping: bool = False  # 求助换题期间忽略局内消息，指令照常处理
    last_help: float = 0.0
    last_hint: float = 0.0
    hint_wait_sent: float = -1.0  # 已对哪次揭开后的冷却发过「等一下」，每个冷却窗口只回一次
    timer: asyncio.Task | None = None
    paid: str = ""  # 这道题扣的是每小时额度（hourly）还是管理员加的题（bonus），没出成时退回去
    wrong: dict = field(default_factory=dict)  # 用户 -> 猜错过的答案（Bank.match 的键），每人最多 _limit 个
    # 有反馈的题型（地点类、盲猜）本题猜错过的：{"key", "title", "km" 或 "row"}，再猜一次不扣次数
    history: list = field(default_factory=list)
    pcm: bytes = b""  # 听歌猜番：解码好的音频，见 audio.decode
    peek: object = None  # 盲猜萝卜：对比表旁边放的一格设定图，整道题不变
    song: str = ""  # 听歌猜番：答案卡上写的歌名和歌手
    avatar: object = None  # 猜群友：头像（只在内存里）
    plan: list = field(default_factory=list)  # 猜群友：每段露哪几格，见 members.plan
    roster: object = None  # 猜群友：开题时的群成员，认人用，见 members.Roster
    cast: list = field(default_factory=list)  # 猜声优：这道题的四个角色 [(图, 作品名)]，按露出的顺序
    votes: dict = field(default_factory=dict)  # 猜K线、两国的猜地点匹配：用户 -> (名字, 猜的)，按说的先后，每人只认第一句
    nudged: set = field(default_factory=set)  # 猜K线：提醒过「要带数字」的人，每人只提醒一次

    def left(self) -> int:
        return max(0, round(self.deadline - time.monotonic()))

    @property
    def key(self) -> str:
        """答案在 Bank.match 里的键：地点类是国家 / 都道府县代码。"""
        return self.entry.get("group", self.entry["id"])


class GuessPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.data_dir = StarTools.get_data_dir("astrbot_plugin_guessless")
        self.bank = Bank(self.data_dir, config)
        self.rounds: dict[str, Round] = {}  # 群号 -> 进行中的题目，一个群同时只有一道
        # 题型 -> 最近出过的题（组），出题时避开；存盘是为了重启后不从头随机、刚出过的又出
        recent = load_json(self.data_dir / "recent.json") or {}
        self.recent = {cat: deque(recent.get(cat, []), maxlen=RECENT) for cat in MODES}
        used = load_json(self.data_dir / "recent_ids.json") or {}
        self.used = {cat: deque(used.get(cat, []), maxlen=USED) for cat in MODES}
        self.scores = load_json(self.data_dir / "scores.json") or {}
        progress = load_json(self.data_dir / "jpword_levels.json") or {}
        self.jpword_levels: dict[str, int] = progress.get("levels", {})
        self.jpword_cooldowns: dict[str, float] = progress.get("cooldowns", {})
        self.jpword_triggered: dict[str, float] = progress.get("triggered", {})
        self.paused: set[str] = set(load_json(self.data_dir / "paused.json") or [])
        # 群号 -> 最近一小时内开题的时间戳，所有猜题共用一个额度；存盘是为了重启不清零
        self.quota: dict[str, list[float]] = load_json(self.data_dir / "quota.json") or {}
        # 群号 -> 管理员额外放开的题数，每小时额度用完后再扣，不过期
        self.bonus: dict[str, int] = load_json(self.data_dir / "bonus.json") or {}
        # 群号 -> 管理员临时解禁宵禁到什么时候（时间戳），过了就照常宵禁
        self.curfew_lifts: dict[str, float] = load_json(self.data_dir / "curfew_lifts.json") or {}
        self._announcer: asyncio.Task | None = None
        # 群号 -> 发消息用的 unified_msg_origin，整点播报排行榜要用；群里有人说话就记下
        self.origins: dict[str, str] = load_json(self.data_dir / "origins.json") or {}
        # 群号 -> 上次播报时各题型的答对次数 {题型: {用户: 次数}}，算「这段时间新增」，没变就不播
        self.broadcasts: dict[str, dict] = load_json(self.data_dir / "broadcasts.json") or {}
        self._slot, self._due = self._board_slot(), set()
        self._broadcaster: asyncio.Task | None = None
        self.member_bags: dict[str, set] = {}  # 群号 -> 这一轮猜群友出过题的人，都出过了再清空

    async def initialize(self):
        self.bank.start()
        # 本地题库先升级，避免旧缓存无档位、被前面的联网建库拖住。
        if self.bank._stale("jpword"):
            await BLIND["jpword"].build(self.bank)
        # 上次退出时还没结束的题（重启、停机时恰好有人在猜）：退额度，连上平台后公布答案
        if voided := load_json(self.data_dir / "rounds.json"):
            for gid, rec in voided.items():
                self._quota_refund(gid, rec.get("paid", ""))
            save_json(self.data_dir / "rounds.json", {})
            self._announcer = asyncio.create_task(self._announce_void(voided))
        self._broadcaster = asyncio.create_task(self._broadcast_loop())

    async def terminate(self):
        for rnd in self.rounds.values():
            if rnd.timer:
                rnd.timer.cancel()
        for task in (self._announcer, self._broadcaster):
            if task:
                task.cancel()
        await self.bank.close()

    @filter.command("猜游戏")
    @active_user
    async def guess_game(self, event: AstrMessageEvent):
        """开一道猜游戏（Metacritic 评分榜）"""
        async for r in self._start(event, "game"):
            yield r

    @filter.command("猜动画")
    @active_user
    async def guess_anime(self, event: AstrMessageEvent):
        """开一道猜动画（Bangumi 热门）"""
        async for r in self._start(event, "anime"):
            yield r

    @filter.command("听歌猜番")
    @active_user
    async def guess_anisong(self, event: AstrMessageEvent):
        """开一道听歌猜番（动画 OP / ED 片段）"""
        async for r in self._start(event, "anisong"):
            yield r

    @filter.command("猜宝可梦")
    @active_user
    async def guess_pokemon(self, event: AstrMessageEvent):
        """开一道猜宝可梦（全国图鉴）"""
        async for r in self._start(event, "pokemon"):
            yield r

    @filter.command("猜萝卜")
    @active_user
    async def guess_mecha(self, event: AstrMessageEvent):
        """开一道猜萝卜（高达和超级机器人大战的机体）"""
        async for r in self._start(event, "mecha"):
            yield r

    @filter.command("猜Vtuber", alias=VTUBER_ALIASES)
    @active_user
    async def guess_vtuber(self, event: AstrMessageEvent):
        """开一道猜Vtuber（B 站上国内外的虚拟主播）"""
        async for r in self._start(event, "vtuber"):
            yield r

    @filter.command("猜魔兽地图", alias=WOW_ALIASES)
    @active_user
    async def guess_wow(self, event: AstrMessageEvent):
        """开一道猜魔兽地图（魔兽世界的游戏截图，猜是哪张地图）"""
        async for r in self._start(event, "wow"):
            yield r

    @filter.command("猜群友")
    @active_user
    async def guess_member(self, event: AstrMessageEvent):
        """开一道猜群友（看头像的一小块）"""
        async for r in self._start(event, "member"):
            yield r

    @filter.command("猜老师", alias=TEACHER_ALIASES)
    @active_user
    async def guess_teacher(self, event: AstrMessageEvent):
        """开一道猜老师（日本 AV 女优的官方头像模糊处理）"""
        async for r in self._start(event, "teacher"):
            yield r

    @filter.command("猜声优", alias=SEIYUU_ALIASES)
    @active_user
    async def guess_seiyuu(self, event: AstrMessageEvent):
        """开一道猜声优（日本女声优配过的四个角色，猜是谁配的）"""
        async for r in self._start(event, "seiyuu"):
            yield r

    @filter.command("猜地点", alias=GEO_ALIASES)
    @active_user
    async def guess_geo(self, event: AstrMessageEvent):
        """开一道猜地点（Google 街景，猜国家）"""
        async for r in self._start(event, "geo"):
            yield r

    @filter.command("猜国家")
    @active_user
    async def guess_country(self, event: AstrMessageEvent):
        """猜国家（暂时下线）"""
        async for r in self._start(event, "country"):
            yield r

    @filter.command("猜日本地点", alias=JPGEO_ALIASES)
    @active_user
    async def guess_jpgeo(self, event: AstrMessageEvent):
        """开一道猜日本地点（日本街景，猜都道府县）"""
        async for r in self._start(event, "jpgeo"):
            yield r

    @filter.command("猜地点匹配", alias=GEOMATCH_ALIASES)
    @active_user
    async def guess_geomatch(self, event: AstrMessageEvent):
        """开一道猜地点匹配（同一片地区四国的街景，按图号说出各是哪国）"""
        async for r in self._start(event, "geomatch"):
            yield r

    @filter.command("猜日本地点匹配", alias=JPGEOMATCH_ALIASES)
    @active_user
    async def guess_jpgeomatch(self, event: AstrMessageEvent):
        """开一道猜日本地点匹配（同一地方四个都道府县的街景，按图号说出各是哪个县）"""
        async for r in self._start(event, "jpgeomatch"):
            yield r

    @filter.command("猜K线", alias=KLINE_ALIASES)
    @active_user
    async def guess_kline(self, event: AstrMessageEvent):
        """开一道猜K线（A 股、日股、美股的一段日 K，猜之后 20 个交易日涨跌几个点）"""
        async for r in self._start(event, "kline"):
            yield r

    @filter.command("游戏排行榜")
    @active_user
    async def game_board(self, event: AstrMessageEvent):
        """猜游戏答对次数排行"""
        yield self._board(event, "game")

    @filter.command("动画排行榜")
    @active_user
    async def anime_board(self, event: AstrMessageEvent):
        """猜动画答对次数排行"""
        yield self._board(event, "anime")

    @filter.command("听歌猜番排行榜")
    @active_user
    async def anisong_board(self, event: AstrMessageEvent):
        """听歌猜番答对次数排行"""
        yield self._board(event, "anisong")

    @filter.command("宝可梦排行榜")
    @active_user
    async def pokemon_board(self, event: AstrMessageEvent):
        """猜宝可梦答对次数排行"""
        yield self._board(event, "pokemon")

    @filter.command("萝卜排行榜")
    @active_user
    async def mecha_board(self, event: AstrMessageEvent):
        """猜萝卜答对次数排行"""
        yield self._board(event, "mecha")

    @filter.command("Vtuber排行榜", alias=VTUBER_BOARD_ALIASES)
    @active_user
    async def vtuber_board(self, event: AstrMessageEvent):
        """猜Vtuber答对次数排行"""
        yield self._board(event, "vtuber")

    @filter.command("魔兽地图排行榜", alias=WOW_BOARD_ALIASES)
    @active_user
    async def wow_board(self, event: AstrMessageEvent):
        """猜魔兽地图答对次数排行"""
        yield self._board(event, "wow")

    @filter.command("群友排行榜")
    @active_user
    async def member_board(self, event: AstrMessageEvent):
        """猜群友答对次数排行"""
        yield self._board(event, "member")

    @filter.command("老师排行榜")
    @active_user
    async def teacher_board(self, event: AstrMessageEvent):
        """猜老师答对次数排行"""
        yield self._board(event, "teacher")

    @filter.command("声优排行榜")
    @active_user
    async def seiyuu_board(self, event: AstrMessageEvent):
        """猜声优答对次数排行"""
        yield self._board(event, "seiyuu")

    @filter.command("地点排行榜")
    @active_user
    async def geo_board(self, event: AstrMessageEvent):
        """猜地点答对次数排行"""
        yield self._board(event, "geo")

    @filter.command("国家排行榜")
    @active_user
    async def country_board(self, event: AstrMessageEvent):
        """猜国家答对次数排行（暂时下线）"""
        yield self._board(event, "country")

    @filter.command("日本地点排行榜")
    @active_user
    async def jpgeo_board(self, event: AstrMessageEvent):
        """猜日本地点答对次数排行"""
        yield self._board(event, "jpgeo")

    @filter.command("地点匹配排行榜")
    @active_user
    async def geomatch_board(self, event: AstrMessageEvent):
        """猜地点匹配答对次数排行"""
        yield self._board(event, "geomatch")

    @filter.command("日本地点匹配排行榜")
    @active_user
    async def jpgeomatch_board(self, event: AstrMessageEvent):
        """猜日本地点匹配答对次数排行"""
        yield self._board(event, "jpgeomatch")

    @filter.command("K线排行榜", alias=KLINE_BOARD_ALIASES)
    @active_user
    async def kline_board(self, event: AstrMessageEvent):
        """猜K线拿第一的次数排行"""
        yield self._board(event, "kline")

    @filter.command("排行榜", alias=ALL_BOARDS_ALIASES)
    @active_user
    async def all_boards(self, event: AstrMessageEvent):
        """管理员：马上发一张各题型的排行榜图，和整点播报的一样，下次整点从这次算新增"""
        async for r in self._all_boards_now(event):
            yield r

    async def _all_boards_now(self, event: AstrMessageEvent):
        gid = event.get_group_id()
        if not gid:
            return
        if not event.is_admin():
            yield event.plain_result(say("not_admin_board"))
            return
        if gid in self.paused:
            yield event.plain_result(say("paused"))
            return
        if not (card := self._all_boards(gid, say("board_now", time=time.strftime("%H:%M")))):
            yield event.plain_result(say("board_empty_all"))
            return
        self._mark_broadcast(gid)
        yield event.chain_result([Comp.Image.fromBase64(card)])

    @filter.regex(ADD_QUOTA)
    @active_user
    async def add_quota(self, event: AstrMessageEvent):
        """管理员 @bot 发「增加 N 题」（「加题」「再加三道题」「多开 5 题」也行，不说几道是 1 道）：
        本群额外放开 N 道题，每小时额度用完后再用"""
        gid = event.get_group_id()
        if not gid or not event.is_at_or_wake_command:
            return
        event.stop_event()
        if not event.is_admin():
            yield event.plain_result(say("not_admin_quota"))
            return
        m = re.search(ADD_QUOTA, event.message_str.strip())
        n = commands.number(m[1]) if m and m[1] else 1
        if not n or not 0 < n <= 100:
            yield event.plain_result(say("bonus_range"))
            return
        self.bonus[gid] = self.bonus.get(gid, 0) + n
        save_json(self.data_dir / "bonus.json", self.bonus)
        yield event.plain_result(say("bonus_added", n=n, left=self._quota_left(gid)))

    @filter.regex(r"宵禁|解禁")
    @active_user
    async def curfew_admin(self, event: AstrMessageEvent):
        """@bot 说带「宵禁」的话：看本群的宵禁时间（「宵禁」「宵禁几点」）；管理员还可以改时间（「宵禁 00:00-07:00」
        「宵禁改成零点到七点」）、取消（「取消宵禁」「关闭宵禁」）、临时放开 N 小时（「宵禁解禁 2 小时」「解禁两个钟」，
        过了自动恢复）、提前结束解禁（「恢复宵禁」）。改时间直接改插件配置里的 group_curfews，WebUI 里看到的是同一份。"""
        gid = event.get_group_id()
        if not gid or not event.is_at_or_wake_command:
            return
        event.stop_event()
        text = commands.TAIL.sub("", squash(event.message_str))
        span = self._curfew_span(gid)
        lift = re.search(rf"解禁({NUM})个?(?:小时|钟头|钟|h)", text)
        restore = re.search(r"恢复宵禁|宵禁恢复|(?:取消|结束|停止)解禁|解禁(?:取消|结束)", text)
        cancel = re.search(r"(?:取消|关闭|关掉|解除|去掉|删掉|删除|不要|不用)宵禁|宵禁(?:取消|关闭|关掉|解除|关)", text)
        times = re.search(rf"({NUM})(?:[:：点]({NUM}|半|整)?)?[-~到至]({NUM})(?:[:：点]({NUM}|半|整)?)?", text)
        if not (lift or restore or cancel or times or "解禁" in text):
            yield event.plain_result(say("curfew_show", start=span[0], end=span[1]) if span else say("curfew_none"))
            return
        if not event.is_admin():
            yield event.plain_result(say("not_admin_curfew"))
            return
        if restore:
            lifted = self.curfew_lifts.pop(gid, 0) > time.time()
            save_json(self.data_dir / "curfew_lifts.json", self.curfew_lifts)
            yield event.plain_result(say("curfew_restored") if lifted and span else say("curfew_not_lifted"))
        elif lift:
            hours = commands.number(lift[1]) or 0
            if not span:
                yield event.plain_result(say("curfew_none"))
            elif not 0 < hours <= 24:
                yield event.plain_result(say("curfew_lift_range"))
            else:
                self.curfew_lifts[gid] = time.time() + hours * HOUR
                save_json(self.data_dir / "curfew_lifts.json", self.curfew_lifts)
                until = time.strftime("%H:%M", time.localtime(self.curfew_lifts[gid]))
                yield event.plain_result(say("curfew_lifted", n=hours, until=until))
        elif cancel:
            self._set_curfew(gid, "")
            yield event.plain_result(say("curfew_off"))
        elif times:
            minute = {"半": 30, "整": 0, None: 0}
            start, end = ((commands.number(times[i]), minute[times[i + 1]] if times[i + 1] in minute
                           else commands.number(times[i + 1])) for i in (1, 3))
            if None in (*start, *end) or start == end or any(h > 24 or mm > 59 for h, mm in (start, end)):
                yield event.plain_result(say("curfew_usage"))
                return
            start, end = (f"{h % 24:02d}:{mm:02d}" for h, mm in (start, end))
            self._set_curfew(gid, f"{start}-{end}")
            yield event.plain_result(say("curfew_set", start=start, end=end))
        else:
            yield event.plain_result(say("curfew_usage"))

    def _set_curfew(self, gid: str, span: str) -> None:
        """改插件配置里本群的宵禁（span 空串是取消），存回配置文件；临时解禁一并作废。"""
        items = [x for x in self.config.get("group_curfews") or [] if not re.match(rf"\s*{gid}\s*[:：]", str(x))]
        self.config["group_curfews"] = [*items, f"{gid}:{span}"] if span else items
        self.config.save_config()
        if self.curfew_lifts.pop(gid, None):
            save_json(self.data_dir / "curfew_lifts.json", self.curfew_lifts)

    # 权限自己判断而不用 permission_type，好回自定义文案
    @filter.command("暂停")
    @active_user
    async def pause(self, event: AstrMessageEvent):
        """管理员：暂停本群猜题，直到「重新开始」"""
        async for r in self._pause(event):
            yield r

    async def _pause(self, event: AstrMessageEvent):
        gid = event.get_group_id()
        if not gid:
            return
        if not event.is_admin():
            yield event.plain_result(say("not_admin"))
            return
        self.paused.add(gid)
        save_json(self.data_dir / "paused.json", sorted(self.paused))
        text = say("pause")
        if (rnd := self.rounds.pop(gid, None)) and rnd.entry:
            if rnd.timer:
                rnd.timer.cancel()
            self._rounds_save()
            text += "\n" + say("pause_void", answer=rnd.entry["answer"])
        yield event.plain_result(text)

    @filter.command("重新开始")
    @active_user
    async def resume(self, event: AstrMessageEvent):
        """管理员：恢复本群猜题"""
        async for r in self._resume(event):
            yield r

    async def _resume(self, event: AstrMessageEvent):
        gid = event.get_group_id()
        if not gid:
            return
        if not event.is_admin():
            yield event.plain_result(say("not_admin"))
            return
        if gid not in self.paused:
            yield event.plain_result(say("not_paused"))
            return
        self.paused.discard(gid)
        save_json(self.data_dir / "paused.json", sorted(self.paused))
        yield event.plain_result(say("resume"))

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    @active_user
    async def on_group_message(self, event: AstrMessageEvent):
        """题目进行中处理「提示」和答案，不需要 @。另外记下群的 unified_msg_origin（整点播报用），
        @bot 说了不存在的「猜xx」回一句。"""
        gid = event.get_group_id()
        if not gid or event.get_sender_id() == event.get_self_id():
            return
        if self.origins.get(gid) != event.unified_msg_origin:
            self.origins[gid] = event.unified_msg_origin
            save_json(self.data_dir / "origins.json", self.origins)
        rnd = self.rounds.get(gid)
        text = event.message_str.strip()
        if not text or text.split()[0] in COMMANDS:
            return
        if event.is_at_or_wake_command and (action := self._command(text, rnd)):
            async for r in self._run(event, *action):
                yield r
            event.stop_event()
            return
        if not rnd or rnd.entry is None:
            return
        if rnd.swapping or (rnd.solo and event.get_sender_id() != rnd.solo):
            return
        if rnd.solo and commands.HELP_ME.fullmatch(commands.TAIL.sub("", squash(text))):
            for chain in await self._jpword_help(gid, rnd):
                yield event.chain_result(chain)
            event.stop_event()
            return
        if rnd.category == "kline":
            if chain := self._kline_vote(gid, rnd, event, text):
                yield event.chain_result(chain)
                event.stop_event()
            return
        if rnd.category in geomatch.PAIRS:  # 没有提示，每人答一次
            if chain := self._geomatch_vote(rnd, event, text):
                yield event.chain_result(chain)
                event.stop_event()
            return

        if commands.HINT.fullmatch(squash(text)):
            now = time.monotonic()
            wait = rnd.last_hint + self.config.get("hint_cooldown_seconds", 5) - now
            if wait > 0:
                # 几个人同时喊：第一个揭开，其余的回一次「等一下」
                if rnd.hint_wait_sent != rnd.last_hint:
                    rnd.hint_wait_sent = rnd.last_hint
                    yield event.plain_result(say("hint_wait", wait=math.ceil(wait)))
            elif rnd.shown < self._steps(rnd):
                rnd.last_hint = now
                rnd.shown += 1
                for chain in self._question(rnd):
                    yield event.chain_result(chain)
            else:
                rnd.last_hint = now
                cat = rnd.category
                b = BLIND.get(cat)
                key = "hint_exhausted" if cat in GRID else "hint_exhausted_blind" if b and not b.quiz else f"hint_exhausted_{cat}"
                if rnd.endless:
                    key = "hint_exhausted_endless"
                yield event.plain_result(say(key if key in LINES else "hint_exhausted_clue", left=rnd.left()))
            event.stop_event()
            return

        if rnd.category in MATCH:
            if chain := self._geomatch_guess(gid, rnd, event, text):
                yield event.chain_result(chain)
                event.stop_event()
            return

        uid, cat = event.get_sender_id(), rnd.category
        if cat == "member" and uid == rnd.key:
            return  # 被猜的群友本人说什么都不算
        wrong = rnd.wrong.setdefault(uid, set())
        limit = self._limit(rnd)
        if limit and len(wrong) >= limit:
            return  # 次数用完了，说对了也不算
        key, item = self._match(rnd, event, text)
        b = BLIND.get(cat)
        if item and b and b.fits and not b.fits(item["attrs"], rnd.entry["attrs"]):
            return
        # 地点类按「说的是哪个地方」判，「几内亚」不算「赤道几内亚」；萝卜同理；其他题型按答案的各种说法判
        if (key == rnd.key) if self.bank.places.get(cat) or cat in BY_KEY else is_correct(text, rnd.cands):
            followup = rnd.followup if rnd.category == "jpword" and rnd.solo else ""
            chain = self._finish(gid, rnd, uid, event.get_sender_name())
            if chain:
                yield event.chain_result(chain)
                if followup:
                    async for r in self._start(event, followup, allow_swap=False, followup=True):
                        yield r
            event.stop_event()
            return
        # 闲聊、说的不是任何一道题的答案，不算次数
        if key is None:
            if self._unknown_mode(event, text):
                yield event.plain_result(say("unknown_mode"))
                event.stop_event()
            return
        if seen := next((h for h in rnd.history if h["key"] == key), None):
            yield event.plain_result(self._repeat(rnd, seen))
            event.stop_event()
            return
        if key in wrong:
            return
        wrong.add(key)
        if cat == "jpword" and rnd.solo:
            if chain := self._finish(gid, rnd, reason="jpword_solo_wrong"):
                yield event.chain_result(chain)
            event.stop_event()
            return
        if (b := BLIND.get(cat)) and b.quiz:
            return  # 文字题猜错只计次，连次数用完也不打断群聊
        name = event.get_sender_name() or uid
        reply, card = self._feedback(rnd, key, item)
        if b and b.rows and len(rnd.history) >= self._board_rows(cat):
            if rnd.timer:
                rnd.timer.cancel()
            if chain := self._finish(gid, rnd, reason=f"{cat}_rows_used"):
                yield event.chain_result(chain)
            event.stop_event()
            return
        if reply and limit and len(wrong) < limit:
            reply += "。" + say("guess_left", name=name, left=limit - len(wrong))
        if limit and len(wrong) >= limit:
            reply = "。".join(x for x in (reply, say("guess_used_up", name=name, limit=limit)) if x)
        if reply or card:
            yield event.chain_result([*([Comp.Plain(reply)] if reply else []), *card])
            event.stop_event()

    @active_user
    async def _start(self, event: AstrMessageEvent, cat: str, *, allow_swap: bool = True, followup: bool = False):
        """开题。听歌猜番除了卡片还要另发一条语音，所以这里是生成器，可能产出两条消息。
        bot 管理员（AstrBot 的 admins_id，不是群主、群管理员）不受宵禁和每小时额度限制，开的题也不占额度；
        暂停、一个群同时一道、题库没建好照样拦。"""
        gid = event.get_group_id()
        if not gid:
            yield event.plain_result(say("group_only"))
            return
        if cat in OFFLINE:
            if not followup:
                yield event.plain_result(say("offline"))
            return
        if gid in self.paused:
            if not followup:
                yield event.plain_result(say("paused"))
            return
        admin = event.is_admin()
        if not admin and (curfew := self._curfew(gid)):
            yield event.plain_result(say("curfew", start=curfew[0], end=curfew[1]))
            return
        if cur := self.rounds.get(gid):
            if not followup:
                if cur.entry is None:
                    yield event.plain_result(say("preparing"))
                else:
                    yield event.plain_result(say("busy_endless" if cur.endless else "busy", kind=MODES[cur.category],
                                                 name=cur.solo_name or say("solo_opener"), left=cur.left()))
            return
        # 先检查额度，替换题免费也不能在额度用完后开题。
        if not admin:
            limit, used, _ = self._quota_window(gid)
            if limit and used >= limit and self.bonus.get(gid, 0) <= 0:
                yield event.plain_result(self._quota_full(gid))
                return
        if cat != "member" and not self.bank.ready(cat):
            yield event.plain_result(say("not_ready", kind=MODES[cat], status=self.bank.status[cat]))
            return
        origin = cat
        endless = allow_swap and self._jpword_swap(event, cat)
        if endless:
            cat = "jpword"
        paid = "" if admin or endless else self._quota_take(gid)  # 空串：不占额度，没出成也不用退
        if not admin and not endless and not paid:
            yield event.plain_result(self._quota_full(gid))
            return

        # 先占位再下载图片，防止下载期间被重复开题
        rnd = self.rounds[gid] = Round(
            cat, event.unified_msg_origin, paid=paid, endless=endless,
            solo=event.get_sender_id() if endless else "",
            solo_name=(event.get_sender_name() or say("solo_opener")) if endless else "",
            followup=origin if endless else "",
            opener=str(event.get_sender_id()),
            level=self._jpword_level(str(event.get_sender_id())) if cat == "jpword" else 0,
        )
        try:
            found = await (self._prepare_member(rnd, event) if cat == "member" else self._prepare(rnd))
        except Exception as e:
            logger.error(f"[guess] picking {cat} failed: {e}")
            found = None
        if not found:
            self.rounds.pop(gid, None)
            self._quota_refund(gid, paid)  # 没出成题不算
            yield event.plain_result(say("pick_failed" if found is None else "member_none"))
            return
        if self.rounds.get(gid) is not rnd:  # 下载期间被暂停了
            yield event.plain_result(say("paused"))
            return

        # 盲猜要一个个推，两分钟不够；日本的市町村有一千七百多个、中国的地级行政区三百多个，单独设了更长的
        b = BLIND.get(cat)
        shared, default = ("blind_round_seconds", 300) if b and not b.quiz else ("round_seconds", 120)
        seconds = self._setting(cat, "round_seconds", shared, default)
        rnd.cands = candidates(rnd.entry["names"])
        if not rnd.endless:
            rnd.deadline = time.monotonic() + seconds
            rnd.timer = asyncio.create_task(self._expire(gid, rnd, seconds))
        self._rounds_save()
        if rnd.endless and rnd.solo:
            self.jpword_triggered[str(rnd.solo)] = time.time()
            self._jpword_save()
        for i, chain in enumerate(self._question(rnd)):
            if rnd.endless and i == 0:
                chain.insert(0, Comp.Plain(say("jpword_swapped", name=rnd.solo_name, origin=MODES[rnd.followup])))
            elif followup and i == 0:
                chain.insert(0, Comp.Plain(say("jpword_followup", kind=MODES[cat])))
            yield event.chain_result(chain)

    def _jpword_swap(self, event: AstrMessageEvent, cat: str) -> bool:
        """名单内的人按配置范围替换，默认覆盖所有可开题型；直接猜日语仍是普通限时局。"""
        uid = str(event.get_sender_id())
        modes = self.config.get("jpword_trigger_modes") or ["any"]
        return (
            not self._jpword_cooling(event) and not self._jpword_trigger_cooling(uid) and cat != "jpword"
            and uid in {str(x) for x in self.config.get("jpword_trigger_uids", [])}
            and ("any" in modes or cat in modes)
            and self.bank.ready("jpword")
            and random.random() < self.config.get("jpword_trigger_rate", 0.5)
        )

    async def _jpword_help(self, gid: str, rnd: Round) -> list[list]:
        """先备新题再更新原局，失败保留原题；冷却内的求助静默忽略，避免刷屏。"""
        if time.monotonic() - rnd.last_help < self.config.get("hint_cooldown_seconds", 5):
            return []
        rnd.swapping = True
        try:
            fresh = Round(rnd.category, rnd.umo, endless=rnd.endless, solo=rnd.solo,
                          solo_name=rnd.solo_name, followup=rnd.followup,
                          paid=rnd.paid, level=rnd.level, opener=rnd.opener)
            if not await self._prepare(fresh, previous=rnd):
                raise RuntimeError("未能准备新题")
            fresh.cands = candidates(fresh.entry["names"])
            chains = self._question(fresh)
            if self.rounds.get(gid) is not rnd:
                return []  # 准备期间被管理员暂停，不让旧局复活
            before = vars(rnd).copy()
            vars(rnd).update(vars(fresh), swapping=True)
            try:
                self._rounds_save()  # 发新题前保存新答案，重启时仍能正确收尾
            except Exception:
                vars(rnd).update(before)
                raise
            chains[0].insert(0, Comp.Plain(say("jpword_help_swapped")))
            return chains
        except Exception as e:
            logger.error(f"[guess] replacing jpword failed: {e}")
            return [[Comp.Plain(say("jpword_help_failed"))]] if self.rounds.get(gid) is rnd else []
        finally:
            rnd.last_help = time.monotonic()
            rnd.swapping = False

    async def _prepare(self, rnd: Round, previous: Round | None = None) -> bool:
        """抽题，备好题图、答案卡的图、提示（听歌猜番还有音频）。素材下载失败换一道，最多 3 次。"""
        cat = rnd.category
        for _ in range(3):
            if cat in MATCH:
                pick = geomatch.pick_pair if cat in geomatch.PAIRS else geomatch.pick
                entry = pick(cat, self.bank.entries[cat], self.recent[cat])
            else:
                options = {}
                if cat == "jpword":
                    options["level"] = rnd.level
                    if previous:
                        options["skip"] = {e["id"] for e in self.bank.entries[cat]
                                           if candidates(e["names"]) & previous.cands}
                entry = self.bank.pick(cat, self.recent[cat], self.used[cat], **options)
            if previous and (entry["id"] == previous.entry["id"] or candidates(entry["names"]) & previous.cands):
                continue  # 求助不能换回同一道题或同一个答案
            try:
                await self._load(rnd, entry)
                if cat == "jpword":
                    rnd.level = entry["level"]
            except Exception as e:
                logger.warning(f"[guess] media of {entry['id']} failed: {e}")
                continue
            self.recent[cat].append(entry.get("group", entry["id"]))
            save_json(self.data_dir / "recent.json", {c: list(q) for c, q in self.recent.items() if q})
            if entry.get("group", entry["id"]) != entry["id"] and cat not in MATCH:
                self.used[cat].append(entry["id"])
                save_json(self.data_dir / "recent_ids.json", {c: list(q) for c, q in self.used.items() if q})
            return True
        raise RuntimeError("连续 3 道题都未能备好")

    async def _prepare_member(self, rnd: Round, event: AstrMessageEvent) -> bool:
        """猜群友：现拉群成员，开题的人和 bot 不出；本轮出过的先不出，都出过了重来。
        挨个试头像，默认头像、纯色的跳过，试 members.TRIES 个都不行返回 False。"""
        bot = getattr(event, "bot", None)
        if bot is None:
            raise RuntimeError("猜群友只支持 OneBot（QQ）")
        gid = event.get_group_id()
        rows = await bot.call_action("get_group_member_list", group_id=int(gid))
        rows = [m for m in rows or [] if isinstance(m, dict) and m.get("user_id")]
        exclude = {str(event.get_self_id()), str(event.get_sender_id())}
        bag = self.member_bags.setdefault(gid, set())
        if not (pool := members.pick(rows, exclude | bag)):
            bag.clear()
            pool = members.pick(rows, exclude)
        session = self.bank.http()
        for m in pool[: members.TRIES]:
            uid = str(m["user_id"])
            if (face := await members.avatar(session, uid)) is None:
                continue
            name = members.display_name(m)
            joined = time.localtime(m["join_time"]) if m.get("join_time") else None
            rnd.hints = [["入群", f"{joined.tm_year} 年 {joined.tm_mon} 月"]] if joined else []
            rnd.avatar, rnd.plan, rnd.roster = face, members.plan(face), members.Roster(rows)
            rnd.reveal = cards.mosaic(face)
            rnd.entry = {"id": uid, "title": name, "answer": name, "names": [name], "hints": rnd.hints}
            bag.add(uid)
            return True
        return False

    async def _load(self, rnd: Round, entry: dict) -> None:
        cat = rnd.category
        rnd.hints, rnd.image, rnd.reveal = entry["hints"], None, None
        if b := BLIND.get(cat):
            # 对比型只给表里比不出来的线索，文字题只给题面；一开始都没有提示
            rnd.hints, rnd.shown = b.hints(entry), 0
            if b.quiz:
                rnd.image, rnd.reveal = b.quiz(entry), b.quiz(entry, True)
            elif b.board:
                rnd.image = b.board(entry, [], self._board_rows(cat), False)
            else:
                if entry.get("images"):  # 盲猜地点没有图，答案卡用对比表，见 _finish
                    rnd.reveal = cards.load(await self.bank.image(entry), contain=True)
                if b.peek:
                    rnd.peek = cards.peek(rnd.reveal)
                rnd.image = b.table([], say(f"{cat}_empty"), rnd.peek)
        elif cat == "kline":
            bars = await kline.load(self.bank.http(), entry, self.bank.dir)
            rnd.image = cards.kline(bars, kline.WARM, kline.SHOWN, reveal=False)
            rnd.reveal = cards.kline(bars, kline.WARM, kline.SHOWN, reveal=True)
            rnd.hints = kline.question_hints(entry)
            rnd.shown = len(rnd.hints)
            entry = {**entry, **kline.outcome(entry, bars)}
        elif cat == "anisong":
            # OP 比 ED 好认，抽中的概率翻倍
            theme = random.choices(entry["themes"], [2 if t["type"] == "OP" else 1 for t in entry["themes"]])[0]
            rnd.pcm = await audio.decode(await self.bank.audio(theme["audio"]))
            label = f"{theme['type']}{theme['seq'] or ''}"
            rnd.hints = [["曲目", label], *entry["hints"]]
            rnd.song = " · ".join(x for x in (label, theme["song"], " / ".join(theme["artists"])) if x)
            rnd.reveal = cards.load(await self.bank.image(entry))
        elif cat == "teacher":
            # 头像整道题不变，每段按 teacher.STAGES 模糊得不一样（_question），答案卡不模糊
            rnd.avatar = cards.square(await self.bank.image(entry))
            rnd.reveal = cards.blur(rnd.avatar)
        elif cat == "seiyuu":
            # 四个角色整道题不变，前三段一段多露一个、第 5 段露最后一个（_question）；答案卡写上角色名
            cast = seiyuu.cast(entry["chars"], entry.get("games") or [])
            pics = await asyncio.gather(*(self.bank.image(entry, c["image"]) for c in cast))
            rnd.cast = [(pic, c["work"]) for pic, c in zip(pics, cast)]
            rnd.reveal = cards.roles(pics, len(cast), [[c["name"], c["work"]] for c in cast])
        elif cat in MATCH:
            # 四张街景（四国 / 四县各一张，两国的每国两张），图号就是答案的顺序；选项和线索画在卡片的提示里，答案卡在图上写国名
            pics = await self.bank.shots(entry["views"], geomatch.SHOT)
            rnd.image = cards.quad(pics, [""] * len(pics))
            rnd.reveal = cards.quad(pics, [f"{k} {e['title']}" for k, e in zip(entry["key"], entry["spots"])])
            rnd.hints = entry["options"] + entry["clues"]
        elif cat == "wow":
            rnd.image = await self._bright(entry)
            rnd.order = cards.reveal_order(rnd.image)
        elif entry.get("fit") == "panels":
            rnd.image = cards.load_panels(await self.bank.panels(entry))
        elif entry.get("fit") == "outline":
            rings, world, group = self.bank.outline(entry)
            rnd.image = cards.load_outline(rings)  # 出题不画邻国，答案卡再画
            rnd.reveal = cards.load_outline(rings, world, group)
        else:
            rnd.image = cards.load(await self.bank.image(entry), contain=entry.get("fit") == "contain")
            rnd.order = cards.reveal_order(rnd.image)
        rnd.entry = entry

    async def _bright(self, entry: dict, tries: int = 4) -> object:
        """猜魔兽地图的题图：随机试几张，太暗的（洞里的截图几乎全黑）换下一张，都暗就用最亮的。"""
        tried = []
        for url in random.sample(entry["images"], min(tries, len(entry["images"]))):
            img = cards.load(await self.bank.image(entry, url))
            if (light := cards.brightness(img)) >= WOW_MIN_LIGHT:
                return img
            tried.append((light, img))
        return max(tried, key=lambda t: t[0])[1]

    def _hourly_limit(self, gid: str) -> int:
        """本群每小时能开几道：group_hourly_limits 里写了「群号:题数」的按它，没写的用 hourly_limit。0 不限。"""
        for item in self.config.get("group_hourly_limits") or []:
            if (m := re.fullmatch(r"\s*(\d+)\s*[:：]\s*(\d+)\s*", str(item))) and m[1] == gid:
                return int(m[2])
        return self.config.get("hourly_limit", 10)

    def _curfew_span(self, gid: str) -> tuple[str, str] | None:
        """本群设的宵禁 (开始, 结束)，没设返回 None。group_curfews 里每行「群号:开始-结束」，分钟可以不写（0-7）。"""
        for item in self.config.get("group_curfews") or []:
            m = re.fullmatch(
                r"\s*(\d+)\s*[:：]\s*(\d{1,2})(?:[:：](\d{2}))?\s*[-~～]\s*(\d{1,2})(?:[:：](\d{2}))?\s*", str(item)
            )
            if m and m[1] == gid:
                return f"{int(m[2]) % 24:02d}:{int(m[3] or 0):02d}", f"{int(m[4]) % 24:02d}:{int(m[5] or 0):02d}"
        return None

    def _curfew(self, gid: str) -> tuple[str, str] | None:
        """本群现在在不在宵禁里：在就返回 (开始, 结束)，否则 None。开始晚于结束就是跨午夜（23:00-07:00）；
        管理员临时解禁（curfew_lifts）期间不算。"""
        if not (span := self._curfew_span(gid)) or self.curfew_lifts.get(gid, 0) > time.time():
            return None
        now = time.localtime()
        minute = now.tm_hour * 60 + now.tm_min
        start, end = (int(x[:2]) * 60 + int(x[3:]) for x in span)
        inside = start <= minute < end if start <= end else (minute >= start or minute < end)
        return span if inside else None

    @staticmethod
    def _hour_start(now: float) -> float:
        """now 所在整点的时间戳，按本地时间（AstrBot 的时区，Docker 里用 TZ 设）。"""
        t = time.localtime(now)
        return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, 0, 0, 0, 0, -1))

    def _quota_window(self, gid: str) -> tuple[int, int, float]:
        """本群现在这段额度：(能开几道, 开了几道, 几秒后刷新)，能开 0 道是不限。
        整点刷新（默认）一个整点一段，能开每小时题数道；滚动刷新（rolling_quota）把一小时按题数等分，
        每段一道，这段没开的不留到下一段。开题时间存在 quota.json 里（只留这个整点以来的），重启不影响。"""
        now = time.time()
        limit, start, step = self._hourly_limit(gid), self._hour_start(now), HOUR
        self.quota[gid] = [t for t in self.quota.get(gid, []) if t >= start]
        if limit and self.config.get("rolling_quota", False):
            step = HOUR / limit
            start += (now - start) // step * step
            limit = 1
        return limit, sum(t >= start for t in self.quota[gid]), start + step - now

    def _quota_take(self, gid: str) -> str:
        """开题扣额度：先扣这段的额度，用完了扣管理员加的题，都没有返回空串。每小时额度为 0 不限。"""
        limit, used, _ = self._quota_window(gid)
        if not limit or used < limit:
            self.quota[gid].append(time.time())
            paid = "hourly"
        elif self.bonus.get(gid, 0) > 0:
            self.bonus[gid] -= 1
            paid = "bonus"
        else:
            return ""
        self._quota_save()
        return paid

    def _quota_refund(self, gid: str, paid: str) -> None:
        if paid == "hourly" and self.quota.get(gid):
            self.quota[gid].pop()
        elif paid == "bonus":
            self.bonus[gid] = self.bonus.get(gid, 0) + 1
        self._quota_save()

    def _quota_full(self, gid: str) -> str:
        """额度用完时回的话：整点刷新报离整点还有几分钟，滚动刷新报离下一段还有几分钟。"""
        limit, _, wait = self._quota_window(gid)
        wait = max(1, math.ceil(wait / 60))
        if self.config.get("rolling_quota", False):
            return say("quota_rolling", every=f"{60 / self._hourly_limit(gid):.3g}", wait=wait)
        return say("quota", limit=limit, wait=wait)

    def _quota_left(self, gid: str) -> int:
        """现在还能开几道（这段剩下的 + 管理员加的）。"""
        limit, used, _ = self._quota_window(gid)
        return max(0, limit - used) + self.bonus.get(gid, 0)

    def _rounds_save(self) -> None:
        """进行中的题只在内存里，另存一份答案和扣的额度，进程被重启打断时下次启动能收尾。"""
        save_json(self.data_dir / "rounds.json", {
            gid: {"umo": rnd.umo, "category": rnd.category, "answer": rnd.entry["answer"], "paid": rnd.paid,
                  **({"level": rnd.level, "opener": rnd.opener} if rnd.category == "jpword" else {}),
                  **({"endless": True} if rnd.endless else {}),
                  **({"solo": rnd.solo, "solo_name": rnd.solo_name} if rnd.solo else {}),
                  **({"followup": rnd.followup} if rnd.followup else {})}
            for gid, rnd in self.rounds.items() if rnd.entry
        })

    async def _announce_void(self, voided: dict) -> None:
        """刚启动时平台还没连上（NapCat 要过几秒才重连），发不出去就隔 5 秒再试，最多等 3 分钟。"""
        for _ in range(36):
            await asyncio.sleep(5)
            for gid, rec in list(voided.items()):
                text = say("restart_void", kind=MODES.get(rec["category"], ""), answer=rec["answer"])
                try:
                    if await self.context.send_message(rec["umo"], MessageChain([Comp.Plain(text)])):
                        del voided[gid]
                except Exception as e:
                    logger.debug(f"[guess] announcing voided round in {gid} failed, will retry: {e}")
            if not voided:
                return
        logger.warning(f"[guess] gave up announcing voided rounds in {sorted(voided)}")

    def _quota_save(self) -> None:
        save_json(self.data_dir / "quota.json", self.quota)
        save_json(self.data_dir / "bonus.json", self.bonus)

    def _steps(self, rnd: Round) -> int:
        """九宫格 9 格；听歌猜番按片段数；猜群友、猜老师 4 段，猜声优 5 段；街景、轮廓、盲猜宝可梦是整图直接给，「提示」只加文字线索。"""
        if rnd.category in GRID:
            return 9
        if rnd.category == "member":
            return len(members.STAGES)
        if rnd.category == "teacher":
            return len(teacher.STAGES)
        if rnd.category == "seiyuu":
            return seiyuu.STEPS
        if rnd.category == "anisong":
            return len(audio.CLIPS)
        if rnd.category in MATCH:
            return 1 + len(rnd.entry["clues"])
        return len(rnd.hints)

    def _limit(self, rnd: Round) -> int:
        """每人每题最多猜几次，0 不限。盲猜萝卜、盲猜日本 / 中国地点要多猜几个才推得出来，单独设了。"""
        if rnd.category == "jpword" and rnd.solo:
            return 1
        if not rnd.endless and (b := BLIND.get(rnd.category)) and b.default_guesses is not None:
            return self.config.get(f"{rnd.category}_max_guesses", b.default_guesses)
        return 0 if rnd.endless else self._setting(rnd.category, "max_guesses", "max_guesses", 5)

    def _board_rows(self, cat: str) -> int:
        """有限棋盘最多十行，保证字母在卡片上仍然清楚。"""
        return max(1, min(10, int(self.config.get(f"{cat}_rows", BLIND[cat].rows))))

    def _setting(self, cat: str, name: str, shared: str, default):
        """题型自己的设置 {cat}_{name}（_conf_schema.json 里写了才有），没有就用共用的 shared。"""
        return self.config.get(f"{cat}_{name}", self.config.get(shared, default))

    def _card(self, rnd: Round, image, status: str, hints: list) -> list:
        limit = self._limit(rnd)
        tries = say("tries", limit=limit) if limit else say("tries_free")
        note = f"card_note_{rnd.category}" if f"card_note_{rnd.category}" in LINES else "card_note"
        if rnd.category in geomatch.PAIRS:
            note = "card_note_pairs"
        revealed = set(rnd.order[: rnd.shown]) if rnd.category in GRID else None
        card = cards.render(image, revealed, MODES[rnd.category], status, hints, say(note, tries=tries))
        return [Comp.Image.fromBase64(card)]

    def _question(self, rnd: Round) -> list[list]:
        """出题和提示发的消息：一张卡片，标题、进度和提示都画在图上；听歌猜番再加一条语音。"""
        left = say("time_endless") if rnd.endless else say("time_left", left=rnd.left())
        image, status = rnd.image, f"{rnd.shown}/{self._steps(rnd)} · {left}"
        if (b := BLIND.get(rnd.category)) and not b.quiz:
            status = f"已猜 {len(rnd.history)} 次 · {left}"
            if b.rows:
                status = say("board_rows", n=len(rnd.history), total=self._board_rows(rnd.category), left=left)
        if rnd.category == "kline":
            status = f"满 {self._kline_players()} 人揭晓 · {left}"
        if rnd.category in geomatch.PAIRS:
            status = f"到点公布 · {left}"
        if rnd.category == "member":
            image = cards.mosaic(rnd.avatar, *rnd.plan[rnd.shown - 1])
            status = f"露出 {members.LABELS[rnd.shown - 1]} · {left}"
        if rnd.category == "teacher":
            image = cards.blur(rnd.avatar, teacher.STAGES[rnd.shown - 1])
            if rnd.shown == len(teacher.STAGES):
                return [self._card(rnd, image, status, rnd.hints)]
        if rnd.category in MATCH:  # 选项一直在，线索一段多一条
            return [self._card(rnd, image, status, rnd.hints[: geomatch.COUNT + rnd.shown - 1])]
        if rnd.category == "seiyuu":
            shown = seiyuu.revealed(rnd.shown, len(rnd.cast))
            image = cards.roles([pic for pic, _ in rnd.cast], shown, [[work] for _, work in rnd.cast])
            return [self._card(rnd, image, status, seiyuu.clues(rnd.hints, rnd.shown))]
        if rnd.category == "anisong":
            sec = audio.CLIPS[rnd.shown - 1]
            image = cards.music(audio.CLIPS, rnd.shown, say("song_step", n=rnd.shown, sec=sec))
            voice = [Comp.Record.fromBase64(audio.clip(rnd.pcm, sec))]
            return [self._card(rnd, image, status, rnd.hints[: rnd.shown]), voice]
        return [self._card(rnd, image, status, rnd.hints[: rnd.shown])]

    def _match(self, rnd: Round, event: AstrMessageEvent, text: str) -> tuple[str | None, dict | None]:
        """这句话猜的是谁 / 哪个，同 Bank.match。猜群友按开题时的群成员认，@ 了谁就是猜谁。"""
        if rnd.category != "member":
            return self.bank.match(rnd.category, text, prefer=rnd.key)
        self_id = str(event.get_self_id())
        ats = [str(c.qq) for c in event.get_messages() if isinstance(c, Comp.At) and str(c.qq) not in (self_id, "all")]
        key = rnd.roster.find(AT_TEXT.sub(" ", text), ats, rnd.key)
        return key, ({} if key else None)

    def _command(self, text: str, rnd: Round | None) -> tuple[str, object] | None:
        """@bot 说的不是原样的指令时认是哪条：(动作, 题型)，认不出但像是在叫指令的给 ("suggest", [像的说法])。
        有题在进行时只认带「猜」「榜」这类字、又认得准的，其余照常当答案。"""
        s = squash(text)
        if hit := LOOSE.get(s):
            return hit
        busy = rnd is not None and rnd.entry is not None
        if busy and not COMMANDISH.search(s):
            return None
        if hit := commands.intent(text):
            return hit
        if busy or not (UNKNOWN_MODE.match(s) or commands.BOARD.search(s)):
            return None
        # 说的像排行榜就只和排行榜比，像开题就只和开题比，免得「猜宝克梦」建议出「盲猜宝可梦排行榜」
        board = bool(commands.BOARD.search(s))
        hit, names = commands.closest(text, {n: a for n, a in SUGGEST.items() if (a[0] in ("board", "boards")) == board})
        return hit or ("suggest", names)

    @active_user
    async def _run(self, event: AstrMessageEvent, action: str, arg):
        if action == "start":
            async for r in self._start(event, arg):
                yield r
        elif action == "board":
            yield self._board(event, arg)
        elif action == "boards":
            async for r in self._all_boards_now(event):
                yield r
        elif action == "pause":
            async for r in self._pause(event):
                yield r
        elif action == "resume":
            async for r in self._resume(event):
                yield r
        elif action == "help":
            yield event.plain_result(self._help(event.get_group_id()))
        elif event.get_group_id() not in self.paused:  # suggest：暂停中的群不理
            names = "」「".join(arg)
            yield event.plain_result(say("unknown_suggest", names=names) if arg else say("unknown_mode"))

    def _help(self, gid: str) -> str:
        """「帮助」：按类列出现在能玩的，再加上插件配置 help_extra 里给本群写的（「群号:文字」只给那个群，没写群号的都给）。"""
        live = [cat for cat in MODES if cat not in OFFLINE]
        text = say(
            "help",
            grid=" ".join(MODES[c] for c in live if c in GRID or c in ("member", "teacher", "seiyuu")),
            street=" ".join(MODES[c] for c in live if c in ("geo", "jpgeo", "geomatch", "jpgeomatch")),
            other=" ".join(MODES[c] for c in live if c in ("anisong", "kline") or (c in BLIND and BLIND[c].quiz)),
            blind=" ".join(MODES[c] for c in live if c in BLIND and not BLIND[c].quiz),
        )
        for item in self.config.get("help_extra") or []:
            m = re.fullmatch(r"\s*(\d+)\s*[:：](.+)", str(item), re.S)
            if m is None or m[1] == gid:
                text += "\n" + (m[2] if m else str(item)).strip()
        return text

    def _unknown_mode(self, event: AstrMessageEvent, text: str) -> bool:
        """@bot 说了「猜xx」，但没有这个题型（有的话指令已经接走了）。暂停中的群不理。"""
        return (event.is_at_or_wake_command and bool(UNKNOWN_MODE.match(text))
                and event.get_group_id() not in self.paused)

    def _feedback(self, rnd: Round, key: str, item: dict) -> tuple[str, list]:
        """猜错时回什么，(文字, 卡片)：地点类报距离，猜国家再附一张按远近上色的世界地图；
        盲猜回对比表；其他题型不回。"""
        cat = rnd.category
        if (b := BLIND.get(cat)) and (attrs := item.get("attrs")):
            rnd.history.insert(0, {"key": key, "title": item["title"], "row": b.row(attrs, rnd.entry["attrs"])})
            if b.board:
                rows = [(h["title"], h["row"]) for h in reversed(rnd.history)]
                rnd.image = b.board(rnd.entry, rows, self._board_rows(cat), False)
                return say(f"{cat}_wrong", place=item["title"]), self._question(rnd)[0]
            rnd.image = b.table([(h["title"], h["row"]) for h in rnd.history], inset=rnd.peek)
            return say("blind_wrong", place=item["title"]), self._question(rnd)[0]
        spot = rnd.entry.get("spot")
        if "points" not in item or not spot:
            return "", []
        km = geo.distance(item["points"], spot)
        rnd.history.append({"key": key, "title": item["title"], "km": km})
        text = say("guess_far", place=item["title"], dist=say(f"dist_{cat}", km=km))
        return text, (self._globe(rnd) if cat == "country" else [])

    def _repeat(self, rnd: Round, seen: dict) -> str:
        if "km" in seen:
            return say("guess_repeat", place=seen["title"], dist=say(f"dist_{rnd.category}", km=seen["km"]))
        return say("guess_repeat_board", place=seen["title"])

    def _globe(self, rnd: Round) -> list:
        """猜国家猜错时的世界地图：猜过的国家按离答案的远近上色，下面列出来，近的在前。"""
        world, iso = self.bank.world_map()
        guesses = sorted(rnd.history, key=lambda h: h["km"])
        image = world.render({iso.get(h["key"]): cards.heat(h["km"]) for h in guesses}, inset=rnd.image)
        hints = [[h["title"], f"{h['km']} 公里", cards.heat(h["km"])] for h in guesses]
        return self._card(rnd, image, f"已猜 {len(guesses)} 个 · 剩 {rnd.left()} 秒", hints[:9])

    def _progress(self, rnd: Round) -> tuple[str, str]:
        """答对文案的档位和「用了多少」：九宫格按格数，听歌猜番按段数，盲猜按全群猜了几次，其他按线索数。"""
        if (b := BLIND.get(rnd.category)) and not b.quiz:
            n = len(rnd.history) + 1
            return ("correct_fast" if n <= 3 else "correct_slow" if n >= 10 else "correct"), f"{n} 次"
        if rnd.category in MATCH:  # 按要了几条线索
            n, most = rnd.shown - 1, self._steps(rnd) - 1
            return ("correct_fast" if n == 0 else "correct_slow" if n >= most else "correct"), f"{n} 条线索"
        n, steps = rnd.shown, self._steps(rnd)
        edge = max(1, round(steps * 2 / 9))  # 九宫格是 ≤ 2 格算快、≥ 7 格算慢，其他按比例
        tier = "correct_fast" if n <= edge else "correct_slow" if n > steps - edge else "correct"
        unit = {"anisong": "段", "member": "段提示", "teacher": "段模糊", "seiyuu": "段"}.get(
            rnd.category, "格" if rnd.category in GRID else "条线索")
        return tier, f"{n} {unit}"

    def _finish(self, gid: str, rnd: Round, uid: str | None = None, name: str = "", reason: str = "") -> list | None:
        if self.rounds.get(gid) is not rnd:
            return None  # 答对和超时撞在一起，已经结算过
        del self.rounds[gid]
        self._rounds_save()
        entry = rnd.entry
        answer = entry["answer"]
        if rnd.category == "kline":
            text = self._kline_result(gid, rnd)
        elif rnd.category in geomatch.PAIRS:
            text = self._geomatch_result(gid, rnd)
        elif uid:
            if rnd.timer:
                rnd.timer.cancel()
            name = name or uid
            count = self._add_score(gid, rnd.category, uid, name)
            tier, progress = self._progress(rnd)
            text = say(tier, name=name, progress=progress) + "\n" + say("score", answer=answer, count=count)
            if rnd.category == "jpword":
                old = self._jpword_level(uid)
                level = self._jpword_change(uid, 1)
                text += "\n" + say("jpword_level_up" if level > old else "jpword_level_cap", level=level)
        elif rnd.category == "jpword" and rnd.solo and reason == "jpword_solo_wrong":
            seconds = max(0, int(self.config.get("jpword_cooldown_seconds", 1800)))
            level = self._jpword_change(rnd.solo, -1, cooldown=seconds)
            wait = f"{seconds // 60} 分钟" if seconds >= 60 and seconds % 60 == 0 else f"{seconds} 秒"
            text = say("jpword_solo_wrong", answer=answer, level=level) + "\n" + (
                say("jpword_cooldown", wait=wait) if seconds else say("jpword_no_cooldown"))
        else:
            text = say(reason or f"timeout_{rnd.category}") + "\n" + say("answer", answer=answer)
        # 答案卡：整图公开，标题写答案，右上角写原名；猜国家这时才画邻国，听歌猜番写上歌名；
        # 没有图的盲猜（盲猜地点）用对比表，最上面加一行答案自己的资料
        original = entry.get("original", "")
        hints = [["歌曲", rnd.song], *entry["hints"]] if rnd.song else entry["hints"]
        image = rnd.reveal or rnd.image
        b = BLIND.get(rnd.category)
        if b and b.board:
            rows = [(h["title"], h["row"]) for h in reversed(rnd.history)]
            if uid:
                rows.append((entry["title"], b.row(entry["attrs"], entry["attrs"])))
            image = b.board(entry, rows, self._board_rows(rnd.category), True)
        elif b and rnd.reveal is None:
            rows = [(h["title"], h["row"]) for h in rnd.history]
            image = b.table([(entry["title"], b.row(entry["attrs"], entry["attrs"])), *rows])
        card = cards.render(image, None, entry["title"], original if original != entry["title"] else "答案", hints)
        return [Comp.Plain(text), Comp.Image.fromBase64(card)]

    def _jpword_level(self, uid: str) -> int:
        cap = max(1, min(5, int(self.config.get("jpword_max_level", 5))))
        return max(1, min(cap, int(self.jpword_levels.get(uid, self.config.get("jpword_start_level", 1)))))

    def _jpword_change(self, uid: str, delta: int, *, cooldown: int = 0) -> int:
        cap = max(1, min(5, int(self.config.get("jpword_max_level", 5))))
        level = max(1, min(cap, self._jpword_level(uid) + delta))
        self.jpword_levels[uid] = level
        if cooldown:
            self.jpword_cooldowns[uid] = time.time() + cooldown
        self._jpword_save()
        return level

    def _jpword_save(self) -> None:
        save_json(self.data_dir / "jpword_levels.json", {
            "levels": self.jpword_levels, "cooldowns": self.jpword_cooldowns, "triggered": self.jpword_triggered,
        })

    def _jpword_trigger_cooling(self, uid: str) -> bool:
        interval = max(0, int(self.config.get("jpword_trigger_cooldown_seconds", 600)))
        if not interval:
            return False
        last = self.jpword_triggered.get(uid, 0)
        return bool(last and time.time() - last < interval)

    def _jpword_cooling(self, event: AstrMessageEvent) -> bool:
        uid = str(event.get_sender_id())
        until = self.jpword_cooldowns.get(uid, 0)
        if until > time.time():
            return True
        if uid in self.jpword_cooldowns:
            del self.jpword_cooldowns[uid]
            self._jpword_save()
        return False

    def _geomatch_guess(self, gid: str, rnd: Round, event: AstrMessageEvent, text: str) -> list | None:
        """猜地点匹配、猜日本地点匹配收一句：不是一组字母（geomatch.parse）的当闲聊。全对就结算；不对回对了几个，每人最多 _limit 次，
        全群猜过的同一组再说不扣次数。"""
        if (guess := geomatch.parse(text)) is None:
            return None
        uid = event.get_sender_id()
        name = event.get_sender_name() or uid
        wrong, limit = rnd.wrong.setdefault(uid, set()), self._limit(rnd)
        if limit and len(wrong) >= limit:
            return None  # 次数用完了，说对了也不算
        if guess == rnd.entry["key"]:
            return self._finish(gid, rnd, uid, name)
        right = geomatch.right(guess, rnd.entry["key"])
        if any(h["key"] == guess for h in rnd.history):
            return [Comp.Plain(say("geomatch_repeat", guess=guess, right=right))]
        wrong.add(guess)
        rnd.history.append({"key": guess, "right": right})
        reply = say("geomatch_wrong", guess=guess, right=right)
        if limit:
            left = limit - len(wrong)
            reply += "。" + (say("guess_left", name=name, left=left) if left else say("guess_used_up", name=name, limit=limit))
        return [Comp.Plain(reply)]

    def _geomatch_vote(self, rnd: Round, event: AstrMessageEvent, text: str) -> list | None:
        """两国的猜地点匹配收一句：每人只认第一组「ABBA」（geomatch.parse_pair），别的当闲聊。不回对没对，到点一起公布。"""
        uid = event.get_sender_id()
        if uid in rnd.votes or (guess := geomatch.parse_pair(text)) is None:
            return None
        name = event.get_sender_name() or uid
        rnd.votes[uid] = (name, guess)
        return [Comp.Plain(say("pairs_vote", name=name, n=len(rnd.votes)))]

    def _geomatch_result(self, gid: str, rnd: Round) -> str:
        """两国的猜地点匹配到点公布：答对的都记一次。"""
        answer = say("answer", answer=rnd.entry["answer"])
        if not rnd.votes:
            return say("pairs_nobody") + "\n" + answer
        hit = [(uid, name) for uid, (name, guess) in rnd.votes.items() if guess == rnd.entry["key"]]
        for uid, name in hit:
            self._add_score(gid, rnd.category, uid, name)
        if not hit:
            return say("pairs_none", n=len(rnd.votes)) + "\n" + answer
        return say("pairs_right", n=len(rnd.votes), names="、".join(name for _, name in hit)) + "\n" + answer

    def _kline_players(self) -> int:
        return max(1, int(self.config.get("kline_players", 5)))

    def _kline_vote(self, gid: str, rnd: Round, event: AstrMessageEvent, text: str) -> list | None:
        """猜K线收一句：每人只认第一句，凑满 kline_players 个人马上揭晓。不是在猜的话不理，只说了「涨」「跌」的提醒一次要带数字。"""
        uid = event.get_sender_id()
        if uid in rnd.votes:
            return None
        if (value := kline.parse(text)) is None:
            if text in kline.NEED_NUMBER and uid not in rnd.nudged:
                rnd.nudged.add(uid)
                return [Comp.Plain(say("kline_need_number"))]
            return None
        name = event.get_sender_name() or uid
        rnd.votes[uid] = (name, value)
        if (n := len(rnd.votes)) < (total := self._kline_players()):
            return [Comp.Plain(say("kline_vote", name=name, guess=kline.fmt(value), n=n, total=total))]
        if rnd.timer:
            rnd.timer.cancel()
        return self._finish(gid, rnd)

    def _kline_result(self, gid: str, rnd: Round) -> str:
        """猜K线揭晓：按离实际涨跌幅的远近排名次，一样近的先说的在前。第一名记一次战斗力，只有一个人猜的不记。"""
        change, answer = rnd.entry["change"], rnd.entry["answer"]
        reveal = say("kline_reveal", answer=answer, days=kline.AHEAD, change=kline.pct(change))
        if not rnd.votes:
            return say("timeout_kline") + "\n" + reveal
        ranked = sorted(rnd.votes.items(), key=lambda kv: round(abs(kv[1][1] - change), 2))
        lines = [reveal] if len(ranked) >= self._kline_players() else [say("kline_short", n=len(ranked)), reveal]
        lines += [
            say("kline_rank", rank=i, name=name, guess=kline.fmt(value), diff=f"{abs(value - change):.2f}")
            for i, (_, (name, value)) in enumerate(ranked, 1)
        ]
        if len(ranked) < 2:
            return "\n".join([*lines, say("kline_solo")])
        uid, (name, _) = ranked[0]
        count = self._add_score(gid, "kline", uid, name)
        return "\n".join([*lines, say("kline_score", name=name, count=count)])

    async def _expire(self, gid: str, rnd: Round, seconds: int):
        await asyncio.sleep(seconds)
        try:
            if chain := self._finish(gid, rnd):
                await self.context.send_message(rnd.umo, MessageChain(chain))
        except Exception as e:
            logger.error(f"[guess] sending timeout message failed: {e}")

    def _add_score(self, gid: str, cat: str, uid: str, name: str) -> int:
        rec = self.scores.setdefault(gid, {}).setdefault(cat, {}).setdefault(uid, {"name": name, "count": 0})
        rec["name"] = name
        rec["count"] += 1
        save_json(self.data_dir / "scores.json", self.scores)
        return rec["count"]

    def _board(self, event: AstrMessageEvent, cat: str):
        gid = event.get_group_id()
        if cat in OFFLINE:
            return event.plain_result(say("offline"))
        if gid in self.paused:
            return event.plain_result(say("paused"))
        board = self.scores.get(gid, {}).get(cat, {})
        if not board:
            return event.plain_result(say(f"board_empty_{cat}"))
        top = sorted(board.values(), key=lambda r: r["count"], reverse=True)[:10]
        lines = [say("board_title", kind=MODES[cat])]
        lines += [f"{i}. {r['name']}  {r['count']}" for i, r in enumerate(top, 1)]
        return event.plain_result("\n".join(lines))

    def _board_slot(self) -> str:
        """现在属于哪一段播报时间：按本地时间每 board_interval_hours 小时一段。"""
        hours = max(1, self.config.get("board_interval_hours", 1))
        now = time.localtime()
        return f"{now.tm_year}-{now.tm_yday}-{now.tm_hour // hours}"

    async def _broadcast_loop(self) -> None:
        """每分钟看一次：进了新的一段，就给每个有排行的群播一次；正在出题的群等这道题结束再播。"""
        while True:
            await asyncio.sleep(60)
            if not self.config.get("board_interval_hours", 1):
                continue
            if (slot := self._board_slot()) != self._slot:
                self._slot, self._due = slot, set(self.scores)
            for gid in list(self._due):
                if gid in self.rounds:
                    # 不限时局也等结束再播，可能一直推迟。
                    continue
                self._due.discard(gid)
                try:
                    await self._broadcast(gid)
                except Exception as e:
                    logger.error(f"[guess] broadcasting boards to {gid} failed: {e}")

    async def _broadcast(self, gid: str) -> None:
        """整点播报。没人新答对就不播（第一次播除外）。"""
        if gid in self.paused or not (origin := self.origins.get(gid)):
            return
        if self._snapshot(gid) == self.broadcasts.get(gid):
            return
        if not (card := self._all_boards(gid, say("board_broadcast", time=time.strftime("%H:00")))):
            return
        if await self.context.send_message(origin, MessageChain([Comp.Image.fromBase64(card)])):
            self._mark_broadcast(gid)

    def _snapshot(self, gid: str) -> dict:
        """本群现在各题型的答对次数 {题型: {用户: 次数}}。"""
        return {cat: {uid: rec["count"] for uid, rec in recs.items()} for cat, recs in self.scores.get(gid, {}).items()}

    def _mark_broadcast(self, gid: str) -> None:
        """记下这次播报时的答对次数，下次播报的「新增」从这里算。"""
        self.broadcasts[gid] = self._snapshot(gid)
        save_json(self.data_dir / "broadcasts.json", self.broadcasts)

    def _all_boards(self, gid: str, title: str) -> str | None:
        """一张图列出各题型的前几名，名字后面标上次播报以来新答对几次；一个人都没答对过返回 None。"""
        board = self.scores.get(gid, {})
        last = self.broadcasts.get(gid)
        sections = []
        for cat, name in MODES.items():
            if cat in OFFLINE or not board.get(cat):
                continue
            top = sorted(board[cat].items(), key=lambda kv: kv[1]["count"], reverse=True)[:BOARD_TOP]
            # 第一次播没有上次的数，不标新增
            before = (last or {}).get(cat, {})
            rows = [(rank, rec["name"], rec["count"], rec["count"] - before.get(uid, 0) if last else 0)
                    for rank, (uid, rec) in enumerate(top, 1)]
            sections.append((name.removeprefix("猜"), rows))
        return cards.leaderboard(title, sections) if sections else None


def _blind_commands(cat: str) -> None:
    """盲猜题型的开题和排行榜指令，按 BLIND 生成，加新题型不用改这里。AstrBot 按模块和函数名认处理函数，
    名字沿用以前手写的 guess_{cat}、{cat}_board，WebUI 里改过的指令设置不会丢。"""
    b = BLIND[cat]

    async def start(self, event: AstrMessageEvent):
        async for r in self._start(event, cat):
            yield r

    @active_user
    async def board(self, event: AstrMessageEvent):
        yield self._board(event, cat)

    for fn, name, doc, command, alias in (
        (start, f"guess_{cat}", f"开一道{b.command}（{b.desc}）", b.command, set(b.aliases) or None),
        (board, f"{cat}_board", f"{b.command}答对次数排行", BOARDS[cat], None),
    ):
        fn.__name__, fn.__qualname__, fn.__doc__ = name, f"GuessPlugin.{name}", doc
        setattr(GuessPlugin, name, filter.command(command, alias=alias)(fn))


for _cat in BLIND:
    _blind_commands(_cat)
