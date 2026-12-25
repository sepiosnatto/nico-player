"""コメント NG（共有 NG レベル + 自分の NGワード / NGユーザーID）

ニコニコ動画のコメントには `score`（コメントスコア）が付いている。
公式の「コメント非表示レベル」はこのスコアのしきい値で決まる:

    弱   … スコア -10000 以下を非表示
    中   … スコア -4800 以下を非表示
    強   … スコア -1000 以下を非表示

ここには「共有 NG（レベル）」と「自分の NG（NGワード / NGユーザーID）」の
判定だけを置く。Qt にも mpv にも依存しない純粋な処理なので、単体テストで
そのまま呼べる（アプリ本体からは filter_comments を使う）。

nico_config.json に保存するキー:

    ng_shared_level : "off" / "weak" / "medium" / "strong"（既定 "medium"）
    ng_words        : ["ワード", ...]
    ng_user_ids     : ["12345", ...]
"""

import re
import unicodedata

# 共有 NG レベル（値, 表示名, しきい値）。しきい値 None は「非表示にしない」
SHARED_NG_LEVELS = (
    ("off", "オフ", None),
    ("weak", "弱", -10000),
    ("medium", "中", -4800),
    ("strong", "強", -1000),
)

SHARED_NG_VALUES = tuple(value for value, _label, _threshold in SHARED_NG_LEVELS)
SHARED_NG_LABELS = {value: label for value, label, _threshold in SHARED_NG_LEVELS}
SHARED_NG_THRESHOLDS = {
    value: threshold for value, _label, threshold in SHARED_NG_LEVELS
}

# 公式の既定に合わせて「中」から始める
DEFAULT_SHARED_NG_LEVEL = "medium"

# 設定に保存するキー名
CONFIG_LEVEL_KEY = "ng_shared_level"
CONFIG_WORDS_KEY = "ng_words"
CONFIG_USER_IDS_KEY = "ng_user_ids"

# NG ワード・ユーザーID の長さの上限（壊れた設定でも一覧が壊れないように）
MAX_NG_WORD_LENGTH = 100
MAX_NG_ITEMS = 500

# 正規表現で探す本文の長さの上限。コメント本文は通常これよりずっと短い。
# 異常に長い本文で正規表現が暴走するのを避けるための保険で、
# ふつうのワード（部分一致）には適用しない。
MAX_REGEX_SEARCH_LENGTH = 10000


def normalize_shared_ng_level(value) -> str:
    """保存値・設定画面の値を "off"/"weak"/"medium"/"strong" に正す

    知らない値・空・None は既定（中）に戻す。
    """
    try:
        text = str(value or "").strip().lower()
    except Exception:
        return DEFAULT_SHARED_NG_LEVEL
    if text in SHARED_NG_THRESHOLDS:
        return text
    return DEFAULT_SHARED_NG_LEVEL


def shared_ng_threshold(level) -> "float | None":
    """その共有 NG レベルのしきい値（オフなら None）"""
    return SHARED_NG_THRESHOLDS[normalize_shared_ng_level(level)]


def shared_ng_label(level) -> str:
    """その共有 NG レベルの表示名（「中」など）"""
    return SHARED_NG_LABELS[normalize_shared_ng_level(level)]


def _as_text(value) -> str:
    """None や数値を安全に文字列にする（前後の空白は落とす）"""
    if value is None:
        return ""
    try:
        return str(value).strip()
    except Exception:
        return ""


def normalize_ng_word(word) -> str:
    """NG ワードを保存用の形に整える（前後の空白を落とし、長すぎるものは切る）"""
    text = _as_text(word)
    if len(text) > MAX_NG_WORD_LENGTH:
        text = text[:MAX_NG_WORD_LENGTH]
    return text


def normalize_ng_words(words) -> list:
    """NG ワードの一覧を整える（空を除く・重複を除く・順番はそのまま）"""
    if isinstance(words, (str, bytes)):
        # 文字列が1つだけ入っている壊れた設定も受け付ける
        words = [words]
    result = []
    seen = set()
    if isinstance(words, (str, bytes)):
        # 文字列が1つだけ入っている壊れた設定も受け付ける
        words = [words]
    if not isinstance(words, (list, tuple, set)):
        # 辞書・数値などは「設定が壊れている」として空にする
        return result
    for item in words:
        word = normalize_ng_word(item)
        if not word:
            continue
        key = word.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(word)
        if len(result) >= MAX_NG_ITEMS:
            break
    return result


def normalize_ng_user_ids(user_ids) -> list:
    """NG ユーザーID の一覧を整える（数値・文字列のどちらでも受け付ける）"""
    if isinstance(user_ids, (str, bytes)):
        user_ids = [user_ids]
    elif isinstance(user_ids, (int, float)) and not isinstance(user_ids, bool):
        # 1 件だけの数値が入っている設定も受け付ける
        user_ids = [user_ids]
    result = []
    seen = set()
    if not isinstance(user_ids, (list, tuple, set)):
        return result
    for item in user_ids:
        user_id = _as_text(item)
        if not user_id:
            continue
        # 数値で来た 12345.0 のような値も "12345" に寄せる
        try:
            if re.fullmatch(r"\d+\.0+", user_id):
                user_id = user_id.split(".")[0]
        except Exception:
            pass
        if user_id in seen:
            continue
        seen.add(user_id)
        result.append(user_id)
        if len(result) >= MAX_NG_ITEMS:
            break
    return result


def ng_settings_from_config(config) -> dict:
    """nico_config.json の中身から NG 設定を安全に取り出す

    壊れた値（数値・辞書・None など）が入っていても例外にせず、
    既定（中・空のリスト）に寄せた辞書を返す。
    """
    cfg = config if isinstance(config, dict) else {}
    return {
        "level": normalize_shared_ng_level(cfg.get(CONFIG_LEVEL_KEY)),
        "words": normalize_ng_words(cfg.get(CONFIG_WORDS_KEY)),
        "user_ids": normalize_ng_user_ids(cfg.get(CONFIG_USER_IDS_KEY)),
    }


def _search_text(body) -> str:
    """NG ワードと比べる本文の形（全角/半角と大文字/小文字の違いを吸収）"""
    text = _as_text(body)
    if not text:
        return ""
    try:
        return unicodedata.normalize("NFKC", text).casefold()
    except Exception:
        return text.casefold()


def is_regex_ng_word(word: str) -> bool:
    """`/パターン/` の形なら正規表現として扱う"""
    return len(word) >= 3 and word.startswith("/") and word.endswith("/")


class _CompiledNgWords:
    """正規化・コンパイル済みの NG ワード判定器

    ワード側の正規化と正規表現のコンパイルは作るときに一度だけ行い、
    コメント全件で使い回す。本文の正規化も 1 件につき 1 回だけ行う。
    """

    __slots__ = ("_needles", "_patterns")

    def __init__(self, ng_words):
        self._needles = []    # ふつうのワード（正規化済みの検索文字列）
        self._patterns = []   # コンパイル済み正規表現
        for word in normalize_ng_words(ng_words):
            if is_regex_ng_word(word):
                pattern = word[1:-1]
                if not pattern:
                    continue
                try:
                    self._patterns.append(
                        re.compile(pattern, re.IGNORECASE))
                except re.error:
                    # 壊れた正規表現は、そのままの文字列として探す
                    needle = _search_text(pattern)
                    if needle:
                        self._needles.append(needle)
            else:
                needle = _search_text(word)
                if needle:
                    self._needles.append(needle)

    def __bool__(self) -> bool:
        return bool(self._needles or self._patterns)

    def matches_body(self, body) -> bool:
        """コメント本文がどれかの NG ワードに当たるか"""
        if not self:
            return False
        text = _search_text(body)
        if not text:
            return False
        for needle in self._needles:
            if needle in text:
                return True
        if self._patterns:
            # 正規表現だけは、異常に長い本文の先頭だけを見る
            target = text[:MAX_REGEX_SEARCH_LENGTH]
            for pattern in self._patterns:
                if pattern.search(target) is not None:
                    return True
        return False


def match_ng_word(body, word) -> bool:
    """コメント本文が NG ワードに当たるか

    * ふつうのワード … 全角/半角・大文字/小文字を無視した部分一致
    * `/パターン/`   … 正規表現（大文字小文字を無視）。壊れた式は文字列として扱う
    """
    return _CompiledNgWords([word]).matches_body(body)


def comment_score(comment):
    """コメントの score を数値で返す（無い・読めないなら None）"""
    if not isinstance(comment, dict):
        return None
    raw = comment.get("score")
    if raw is None or raw == "":
        return None
    try:
        # bool は数値として扱わない（JSON の true/false が混ざった場合の保険）
        if isinstance(raw, bool):
            return None
        return float(raw)
    except (TypeError, ValueError):
        return None


def comment_user_id(comment) -> str:
    """コメントの投稿者ID（userId）を文字列で返す（無ければ空）"""
    if not isinstance(comment, dict):
        return ""
    return _as_text(comment.get("userId"))


def comment_body(comment) -> str:
    """コメント本文（無ければ空）"""
    if not isinstance(comment, dict):
        return ""
    return _as_text(comment.get("body"))


def should_hide_by_shared_ng(comment, level) -> bool:
    """共有 NG（score のしきい値）で隠すコメントか

    score が無いコメント（投稿直後の自分のコメントなど）は隠さない。
    """
    threshold = shared_ng_threshold(level)
    if threshold is None:
        return False
    score = comment_score(comment)
    if score is None:
        return False
    return score <= threshold


def should_hide_by_ng_word(comment, ng_words) -> bool:
    """自分の NG ワードで隠すコメントか"""
    return _CompiledNgWords(ng_words).matches_body(comment_body(comment))


def should_hide_by_ng_user(comment, ng_user_ids) -> bool:
    """自分の NG ユーザーIDで隠すコメントか"""
    user_id = comment_user_id(comment)
    if not user_id:
        return False
    return user_id in normalize_ng_user_ids(ng_user_ids)


def _should_hide(comment, threshold, matcher, user_ids) -> bool:
    """コンパイル済みの判定材料で 1 件を判定する（filter_comments 用）"""
    if threshold is not None:
        score = comment_score(comment)
        if score is not None and score <= threshold:
            return True
    if matcher.matches_body(comment_body(comment)):
        return True
    user_id = comment_user_id(comment)
    return bool(user_id) and user_id in user_ids


def should_hide_comment(comment, *, level=DEFAULT_SHARED_NG_LEVEL,
                        ng_words=(), ng_user_ids=()) -> bool:
    """この 1 件をコメント欄・弾幕から隠すか（共有 NG と自分の NG の両方を見る）"""
    return _should_hide(
        comment,
        shared_ng_threshold(level),
        _CompiledNgWords(ng_words),
        set(normalize_ng_user_ids(ng_user_ids)),
    )


def filter_comments(comments, *, level=DEFAULT_SHARED_NG_LEVEL,
                    ng_words=(), ng_user_ids=()) -> list:
    """NG に当たるコメントを除いた一覧を返す（並び順はそのまま）

    NG ワードの正規化・正規表現のコンパイルは最初に一度だけ行い、
    コメント全件で使い回す。
    """
    if not comments:
        return []
    threshold = shared_ng_threshold(level)
    matcher = _CompiledNgWords(ng_words)
    user_ids = set(normalize_ng_user_ids(ng_user_ids))
    return [comment for comment in comments
            if not _should_hide(comment, threshold, matcher, user_ids)]


def hidden_count(comments, *, level=DEFAULT_SHARED_NG_LEVEL,
                 ng_words=(), ng_user_ids=()) -> int:
    """NG で隠れる件数（コメント欄の「NG で n 件非表示」表示用）"""
    total = len(comments or [])
    visible = len(filter_comments(comments, level=level, ng_words=ng_words,
                                  ng_user_ids=ng_user_ids))
    return max(0, total - visible)
