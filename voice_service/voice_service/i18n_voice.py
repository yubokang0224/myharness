"""中、英、日、韩多语种语音交互协议、自然过渡垫音、情绪合成指令与语种检测工具。"""

from __future__ import annotations

import random
import re

SUPPORTED_VOICE_LANGS: tuple[str, ...] = ("zh", "en", "ja", "ko", "auto")

VOICE_LANG_LABELS: dict[str, str] = {
    "zh": "中文",
    "en": "英语",
    "ja": "日语",
    "ko": "韩语",
    "auto": "自动识别",
}

# Qwen3-TTS 远端合成接口支持的正式语种枚举名
TTS_LANGUAGE_NAMES: dict[str, str] = {
    "zh": "Chinese",
    "en": "English",
    "ja": "Japanese",
    "ko": "Korean",
}

# 各语种在固定说话人（CustomVoice）模式下的四类情绪语气指令
MULTILINGUAL_EMOTION_INSTRUCTIONS: dict[str, dict[str, str]] = {
    "zh": {
        "日常": "语气轻松自然，像熟悉的同事面对面聊天，语调有起伏，语速适中偏快。",
        "开心": "语气轻快热情，带着自然笑意，语调上扬充满活力，语速略快。",
        "抱歉": "语气温柔诚恳，略带一点歉意和安抚感，语速稍微放缓。",
        "认真": "语气沉稳清晰干练，吐字利落、重点分明，语速适中。",
    },
    "en": {
        "日常": "Speak in natural, warm, conversational English like a helpful colleague, with lively pacing.",
        "开心": "Speak in cheerful, upbeat English with a warm smile in your voice.",
        "抱歉": "Speak in gentle, sincere, reassuring English at a slightly calmer pace.",
        "认真": "Speak in clear, steady, professional English with crisp emphasis on key points.",
    },
    "ja": {
        "日常": "親しみやすい同僚のように、自然で温かみのある日本語でテンポよく話してください。",
        "开心": "明るい笑顔が伝わるような、軽やかで弾む日本語のトーンで話してください。",
        "抱歉": "誠実で穏やかな、少し申し訳なさそうに寄り添う日本語のトーンで話してください。",
        "认真": "落ち着いて明瞭な、要点をはっきり伝えるプロフェッショナルな日本語で話してください。",
    },
    "ko": {
        "日常": "친근한 동료와 대화하듯 자연스럽고 따뜻한 한국어 억양으로 말해주세요.",
        "开心": "밝은 미소가 느껴지는 경쾌하고 활기찬 한국어 톤으로 말해주세요.",
        "抱歉": "차분하고 진심 어린 어조로 부드럽게 양해를 구하는 한국어 톤으로 말해주세요.",
        "认真": "침착하고 또렷하게 핵심을 전달하는 신뢰감 있는 한국어 톤으로 말해주세요.",
    },
}

# 四语种工具调用自然口语过渡垫音池
_MULTILINGUAL_TOOL_NARRATIONS: dict[str, list[tuple[tuple[str, ...], tuple[str, ...]]]] = {
    "zh": [
        (("kb_search", "kb_", "knowledge"), ("嗯，我查一下知识库。", "稍等啊，我翻一下资料。", "行，我帮你查查知识库。")),
        (("production_issue",), ("我看一下现场问题记录。", "稍等，我翻一下现场记录。")),
        (("board_memo",), ("我看一下白板纪要。", "稍等，我查查白板记录。")),
        (("employee_contact", "employee_notify"), ("嗯，我查一下通讯录。", "好嘞，我来处理一下消息通知。")),
        (("internal_api", "mes", "hsjm"), ("稍等啊，我查一下系统数据。", "嗯，我连系统看一下。")),
        (("web_search", "web_fetch", "search"), ("我帮你搜一下。", "稍等，我上网看一眼。")),
        (("skill", "weather"), ("嗯，我马上帮你查。", "好嘞，我来处理一下。", "行，稍等我两秒。")),
        (("ask_agent", "agent"), ("我问一下相关专家。", "稍等，我叫专业搭档一起看下。")),
    ],
    "en": [
        (("kb_search", "kb_", "knowledge"), ("Sure, let me check the knowledge base.", "One moment, looking through our docs.")),
        (("production_issue",), ("Let me check the site issue records.", "Hang on, pulling up the shop-floor log.")),
        (("board_memo",), ("Let me check the morning board notes.", "One second, checking the whiteboard records.")),
        (("internal_api", "mes", "hsjm"), ("Hold on, checking the live system data.", "Sure, connecting to the system now.")),
        (("web_search", "web_fetch", "search"), ("Let me look that up for you.", "One moment, searching right now.")),
        (("skill", "weather"), ("Sure thing, checking right now.", "Got it, give me just a second.")),
        (("ask_agent", "agent"), ("Let me check with our specialist.", "Hold on, consulting the domain expert.")),
    ],
    "ja": [
        (("kb_search", "kb_", "knowledge"), ("はい、ナレッジベースを確認しますね。", "少々お待ちください、資料を調べてみます。")),
        (("production_issue",), ("現場の課題記録を確認しますね。", "少々お待ちください、現場ログを見てみます。")),
        (("board_memo",), ("朝礼ホワイトボードの記録を確認しますね。", "ボードメモを調べてみますね。")),
        (("internal_api", "mes", "hsjm"), ("システムデータを確認しています。", "はい、システムに照会してみますね。")),
        (("web_search", "web_fetch", "search"), ("今すぐ検索してみますね。", "少々お待ちください、調べてみます。")),
        (("skill", "weather"), ("はい、すぐにお調べしますね。", "かしこまりました、少々お待ちください。")),
        (("ask_agent", "agent"), ("専門担当にも確認してみますね。", "少々お待ちください、専門エージェントと連携します。")),
    ],
    "ko": [
        (("kb_search", "kb_", "knowledge"), ("네, 지식베이스를 바로 확인해 볼게요.", "잠시만요, 관련 자료를 찾아보겠습니다.")),
        (("production_issue",), ("현장 이슈 기록을 확인해 볼게요.", "잠시만요, 현장 처리 내역을 조회하겠습니다.")),
        (("board_memo",), ("아침 회의 보드 기록을 확인해 볼게요.", "잠시만요, 화이트보드 회의록을 살펴볼게요.")),
        (("internal_api", "mes", "hsjm"), ("시스템 데이터를 조회해 볼게요.", "네, 시스템에 바로 연결해서 확인하겠습니다.")),
        (("web_search", "web_fetch", "search"), ("바로 검색해 볼게요.", "잠시만요, 정보를 찾아보겠습니다.")),
        (("skill", "weather"), ("네, 바로 확인해 드릴게요.", "알겠습니다, 잠시만 기다려 주세요.")),
        (("ask_agent", "agent"), ("관련 전문가에게 확인해 볼게요.", "잠시만요, 전문 파트너와 함께 살펴보겠습니다.")),
    ],
}

_DEFAULT_NARRATIONS_BY_LANG: dict[str, tuple[str, ...]] = {
    "zh": ("嗯，我处理一下。", "好嘞，稍等我两秒。", "行，我马上看看。"),
    "en": ("Sure, let me check on that.", "Got it, just a moment.", "On it, give me two seconds."),
    "ja": ("はい、ただいま確認しますね。", "かしこまりました、少々お待ちください。"),
    "ko": ("네, 바로 확인해 볼게요.", "알겠습니다, 잠시만 기다려 주세요."),
}

_STILL_WORKING_BY_LANG: dict[str, tuple[str, ...]] = {
    "zh": ("还在查，再等我一下哈。", "快好了，稍等两秒。"),
    "en": ("Still checking, almost there.", "Just a couple more seconds."),
    "ja": ("もうすぐ完了しますので、もう少々お待ちください。", "引き続き確認中です、すぐ出ますよ。"),
    "ko": ("계속 확인 중이에요, 거의 다 됐습니다.", "조금만 더 기다려 주세요, 곧 안내해 드릴게요."),
}

_PERM_PROMPT_BY_LANG: dict[str, str] = {
    "zh": "这一步需要确认一下，你可以直接说确认，或者点屏幕按钮。",
    "en": "This action needs your confirmation. Just say confirm, or click the button on screen.",
    "ja": "この操作には確認が必要です。「確認」とおっしゃるか、画面のボタンを押してください。",
    "ko": "이 작업은 확인이 필요합니다. 확인이라고 말씀하시거나 화면의 버튼을 눌러 주세요.",
}

_ERROR_SPEECH_BY_LANG: dict[str, dict[str, str]] = {
    "zh": {
        "auth": "登录已失效，请重新登录后再试。",
        "gateway": "哎呀，智能体服务暂时连不上，稍后再试一下吧。",
        "turn": "哎呀，刚刚处理时出了点小状况，你再试一次吧。",
    },
    "en": {
        "auth": "Your login session has expired. Please sign in again.",
        "gateway": "Sorry, I cannot reach the agent service right now. Please try again in a moment.",
        "turn": "Oops, something went wrong while processing that. Could you try again?",
    },
    "ja": {
        "auth": "ログインの有効期限が切れました。もう一度ログインしてください。",
        "gateway": "申し訳ありません、現在エージェントサービスに接続できません。少ししてから再度お試しください。",
        "turn": "すみません、処理中に少し問題が発生しました。もう一度お試しいただけますか？",
    },
    "ko": {
        "auth": "로그인 세션이 만료되었습니다. 다시 로그인해 주세요.",
        "gateway": "죄송합니다, 현재 에이전트 서비스에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.",
        "turn": "앗, 처리 중에 작은 문제가 발생했어요. 다시 한 번 말씀해 주시겠어요?",
    },
}

_HANGUL_RE = re.compile(r"[\uac00-\ud7a3]")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")


def normalize_voice_lang(raw: str | None) -> str:
    """将客户端或识别器传入的语言标识归一化为 zh / en / ja / ko / auto。"""
    cleaned = (raw or "").strip().lower().replace("_", "-")
    if cleaned in ("", "zh", "zh-cn", "zh-hans", "zh-tw", "chinese", "<|zh|>", "<|yue|>"):
        return "zh"
    if cleaned in ("en", "en-us", "en-gb", "english", "<|en|>"):
        return "en"
    if cleaned in ("ja", "ja-jp", "jp", "japanese", "<|ja|>"):
        return "ja"
    if cleaned in ("ko", "ko-kr", "kr", "korean", "<|ko|>"):
        return "ko"
    if cleaned in ("auto", "detect"):
        return "auto"
    prefix = cleaned.split("-", 1)[0]
    if prefix in ("zh", "en", "ja", "ko"):
        return prefix
    return "zh"


_SPOKEN_SWITCH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(换成|改用|切成|切换成|切换到|用|说|讲|跟我说|和我说).{0,4}(韩语|韩文|朝鲜语)|speak\s+(in\s+)?korean|switch\s+to\s+korean|한국어로\s*(말|대답|대화)",
            re.IGNORECASE,
        ),
        "ko",
    ),
    (
        re.compile(
            r"(换成|改用|切成|切换成|切换到|用|说|讲|跟我说|和我说).{0,4}(日语|日文)|speak\s+(in\s+)?japanese|switch\s+to\s+japanese|日本語で\s*(話|答|会話)",
            re.IGNORECASE,
        ),
        "ja",
    ),
    (
        re.compile(
            r"(换成|改用|切成|切换成|切换到|用|说|讲|跟我说|和我说).{0,4}(英语|英文)|speak\s+(in\s+)?english|switch\s+to\s+english|英語で\s*(話|答)",
            re.IGNORECASE,
        ),
        "en",
    ),
    (
        re.compile(
            r"(换回|换成|改用|切回|切成|切换成|切换到|用|说|讲|跟我说|和我说).{0,4}(中文|普通话|汉语)|speak\s+(in\s+)?chinese|switch\s+to\s+chinese|中国語で\s*(話|答)|중국어로\s*(말|대답)",
            re.IGNORECASE,
        ),
        "zh",
    ),
)
_QUESTION_ONLY_RE = re.compile(r"(会说|能说|懂不懂|会不会|能不能说).{0,6}(吗|么|\?|？)")


def detect_spoken_lang_switch(text: str) -> str | None:
    """检测用户是否通过口头指令明确要求切换后续对话语种（排除单纯询问‘你会说某语吗’）。"""
    cleaned = (text or "").strip()
    if not cleaned or _QUESTION_ONLY_RE.search(cleaned):
        return None
    for pattern, lang_code in _SPOKEN_SWITCH_PATTERNS:
        if pattern.search(cleaned):
            return lang_code
    return None


def detect_text_lang(text: str, *, fallback: str = "zh") -> str:
    """根据文本字符集分布精准推断单句语种（保证合成发音与实际文字脚本 100% 一致）。"""
    fb = fallback if fallback in ("zh", "en", "ja", "ko") else "zh"
    if not text:
        return fb
    if _HANGUL_RE.search(text):
        return "ko"
    if _KANA_RE.search(text):
        return "ja"
    han_count = len(_HAN_RE.findall(text))
    latin_count = len(_LATIN_RE.findall(text))
    if han_count > 0 and han_count * 2 >= latin_count:
        # 日语模式下若仅为 1~3 个纯日文汉字短词（如“了解”“確認”），保留日语发音
        if fb == "ja" and han_count <= 3:
            return "ja"
        return "zh"
    if latin_count >= 2 and han_count == 0:
        return "en"
    return fb


def resolve_turn_lang(configured_lang: str, user_text: str, detected_asr_lang: str = "") -> str:
    """综合会话设定语种、声学检测语种与文本字符特征，决定本轮实际应答与播报语种。"""
    norm_cfg = normalize_voice_lang(configured_lang)
    if norm_cfg in ("zh", "en", "ja", "ko"):
        return norm_cfg
    # auto 模式下优先参考文本显著脚本特征，其次采用声学语种标签
    if detected_asr_lang:
        norm_asr = normalize_voice_lang(detected_asr_lang)
        if norm_asr in ("zh", "en", "ja", "ko"):
            return detect_text_lang(user_text, fallback=norm_asr)
    return detect_text_lang(user_text, fallback="zh")


def get_tool_narration(tool_name: str, lang: str = "zh") -> str:
    """按当前语种返回工具启动时的自然口语垫音。"""
    target = lang if lang in _MULTILINGUAL_TOOL_NARRATIONS else "zh"
    lowered = (tool_name or "").lower()
    for keys, candidates in _MULTILINGUAL_TOOL_NARRATIONS[target]:
        if any(k in lowered for k in keys):
            return random.choice(candidates)
    return random.choice(_DEFAULT_NARRATIONS_BY_LANG[target])


def get_still_working_narration(lang: str = "zh") -> str:
    """按当前语种返回长耗时工具等待安抚语。"""
    target = lang if lang in _STILL_WORKING_BY_LANG else "zh"
    return random.choice(_STILL_WORKING_BY_LANG[target])


def get_permission_prompt_speech(lang: str = "zh") -> str:
    """按当前语种返回安全确认提示播报语。"""
    target = lang if lang in _PERM_PROMPT_BY_LANG else "zh"
    return _PERM_PROMPT_BY_LANG[target]


def get_error_speech(kind: str, lang: str = "zh") -> str:
    """按当前语种返回异常安抚播报语。"""
    target = lang if lang in _ERROR_SPEECH_BY_LANG else "zh"
    table = _ERROR_SPEECH_BY_LANG[target]
    return table.get(kind) or table["turn"]
