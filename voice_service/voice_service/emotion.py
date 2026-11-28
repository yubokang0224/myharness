"""语音情绪协议与流式标签解析。

大模型在语音模式下会在回复开头输出极简标签（[日常] / [开心] / [抱歉] / [认真]）。
本模块负责：
1. 在文本流到达时第一时间剥离情绪标签，避免标签出现在前端字幕或被念出来；
2. 通过 EmotionUpdateFrame 沿 Pipecat 流水线保序通知合成服务切换情绪指令或克隆音色；
3. 提供 VoiceDesign 模式的默认声线锚定与四类情绪风格指令。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pipecat.frames.frames import DataFrame

DEFAULT_EMOTION = "日常"
VALID_EMOTIONS: tuple[str, ...] = ("日常", "开心", "抱歉", "认真")

# VoiceDesign 基础声线锚定：同一段描述固定说话人年龄、性别与吐字质感，减少跨句声线漂移
_BASE_VOICE_PERSONA = (
    "二十六岁年轻友善的中国成年女性声音，清晰自然的普通话，吐字亲切真实，像熟悉的同事面对面说话，"
)

DEFAULT_EMOTION_INSTRUCTIONS: dict[str, str] = {
    "日常": _BASE_VOICE_PERSONA + "语气轻松自然，有真实聊天的语调起伏，语速适中偏快。",
    "开心": _BASE_VOICE_PERSONA + "语气轻快热情，带着自然笑意，语调上扬充满活力，语速略快。",
    "抱歉": _BASE_VOICE_PERSONA + "语气温柔诚恳，略带一点歉意和安抚感，语速稍微放缓。",
    "认真": _BASE_VOICE_PERSONA + "语气沉稳清晰干练，吐字利落、重点分明，语速适中。",
}

# CustomVoice 固定说话人情绪指令：说话人声纹已固定，仅控制情绪、笑意与节奏
CUSTOMVOICE_EMOTION_INSTRUCTIONS: dict[str, str] = {
    "日常": "语气轻松自然，像熟悉的同事面对面聊天，语调有起伏，语速适中偏快。",
    "开心": "语气轻快热情，带着自然笑意，语调上扬充满活力，语速略快。",
    "抱歉": "语气温柔诚恳，略带一点歉意和安抚感，语速稍微放缓。",
    "认真": "语气沉稳清晰干练，吐字利落、重点分明，语速适中。",
}

_OPEN_BRACKETS = {"[", "【"}
_CLOSE_BRACKETS = {"]", "】"}
_INLINE_TAG_RE = re.compile(r"[\[【](日常|开心|抱歉|认真)[\]】]\s*")


@dataclass
class EmotionUpdateFrame(DataFrame):
    """沿流水线保序传递当前轮次/句子的目标情绪。"""

    emotion: str = DEFAULT_EMOTION


def normalize_emotion(emotion: str | None) -> str:
    """将情绪名归一化到四类标准值，未知值回退为默认日常情绪。"""
    cleaned = (emotion or "").strip()
    return cleaned if cleaned in VALID_EMOTIONS else DEFAULT_EMOTION


def parse_kv_mapping(raw: str) -> dict[str, str]:
    """解析形如 '日常:warm,开心:happy' 的环境变量映射串。"""
    result: dict[str, str] = {}
    for item in raw.replace("；", ",").replace(";", ",").split(","):
        part = item.strip()
        if not part:
            continue
        sep = ":" if ":" in part else ("=" if "=" in part else "")
        if not sep:
            continue
        k, v = part.split(sep, 1)
        k, v = k.strip(), v.strip()
        if k and v:
            result[k] = v
    return result


class EmotionTagParser:
    """流式情绪标签剥离器。

    仅在回复最开头探测方括号标签，最多缓冲 4 个字符；确认非标签立即吐出，不增加额外延迟。
    句中若意外再出现标准情绪标签也会静默移除，防止念出方括号文本。
    """

    def __init__(self) -> None:
        self._at_start = True
        self._buf = ""

    def feed(self, chunk: str) -> tuple[str | None, str]:
        """喂入增量文本，返回 (检测到的新情绪或 None, 剥离标签后的可播文本)。"""
        if not chunk:
            return None, ""
        detected: str | None = None

        if self._at_start:
            self._buf += chunk
            stripped = self._buf.lstrip()
            if not stripped:
                return None, ""
            if stripped[0] not in _OPEN_BRACKETS:
                self._at_start = False
                out = self._buf
                self._buf = ""
                return None, self._strip_inline(out)

            # 已以 [ 或 【 开头，检查是否已闭合或超出标准标签长度（2 字 + 两边括号 = 4 字符）
            close_idx = -1
            for idx in range(1, min(len(stripped), 5)):
                if stripped[idx] in _CLOSE_BRACKETS:
                    close_idx = idx
                    break
            if close_idx != -1:
                candidate = stripped[1:close_idx].strip()
                rest = stripped[close_idx + 1 :]
                self._at_start = False
                self._buf = ""
                if candidate in VALID_EMOTIONS:
                    detected = candidate
                    # 剥离标签及紧随其后的空格/换行
                    return detected, self._strip_inline(rest.lstrip(" \t\r\n"))
                return None, self._strip_inline(stripped)

            if len(stripped) < 4:
                # 尚未收齐 4 个字符，继续等待下一个 token
                return None, ""

            # 超过 4 字符仍未闭合，说明不是标准情绪标签，立刻透传
            self._at_start = False
            out = self._buf
            self._buf = ""
            return None, self._strip_inline(out)

        return None, self._strip_inline(chunk)

    def flush(self) -> tuple[str | None, str]:
        """流结束时吐出缓冲中残留的未闭合文本。"""
        if not self._buf:
            return None, ""
        out = self._buf
        self._buf = ""
        self._at_start = False
        return None, self._strip_inline(out)

    @staticmethod
    def _strip_inline(text: str) -> str:
        if "[" not in text and "【" not in text:
            return text
        return _INLINE_TAG_RE.sub("", text)
