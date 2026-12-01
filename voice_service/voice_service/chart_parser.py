"""语音流式回复中的可视化图表代码块剥离器。

作用：
- 在大模型流式输出过程中实时监测围栏代码块（如 ```echarts ... ```）；
- 代码块以外的自然口语文本立即放行给语音合成器朗读与实时字幕显示；
- 代码块内部的全部 JSON 文本 100% 静音拦截（防止语音合成器念出符号与配置项），
  并在代码块闭合时解析为结构化图表配置对象推送给前端对话框渲染。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

_CHART_FENCE_LANGS = {"echarts", "chart", "json", ""}
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_SPOKEN_BULLET_RE = re.compile(r"(?m)^\s*[-*•]\s+")


@dataclass(frozen=True)
class ExtractedChart:
    """从流式回复中剥离出的单个可视化图表配置。"""

    option: dict[str, Any]
    title: str
    chart_type: str


def parse_chart_json(raw_code: str) -> ExtractedChart | None:
    """容错解析图表配置 JSON，校验通过后返回 ExtractedChart。"""
    cleaned = raw_code.strip()
    if not cleaned:
        return None
    # 剥离可能包裹的 option = {...};
    if cleaned.startswith("option") and "=" in cleaned:
        cleaned = cleaned.split("=", 1)[1].strip().rstrip(";")

    parsed: Any = None
    for candidate in (cleaned, _TRAILING_COMMA_RE.sub(r"\1", cleaned)):
        try:
            parsed = json.loads(candidate)
            break
        except ValueError:
            continue

    if not isinstance(parsed, dict) or "series" not in parsed:
        return None

    title = ""
    raw_title = parsed.get("title")
    if isinstance(raw_title, dict):
        title = str(raw_title.get("text") or "").strip()
    elif isinstance(raw_title, list) and raw_title and isinstance(raw_title[0], dict):
        title = str(raw_title[0].get("text") or "").strip()
    elif isinstance(raw_title, str):
        title = raw_title.strip()

    chart_type = "bar"
    raw_series = parsed.get("series")
    first_series = None
    if isinstance(raw_series, list) and raw_series:
        first_series = raw_series[0]
    elif isinstance(raw_series, dict):
        first_series = raw_series
    if isinstance(first_series, dict) and first_series.get("type"):
        chart_type = str(first_series["type"]).strip().lower()

    return ExtractedChart(
        option=parsed,
        title=title or "业务数据统计图表",
        chart_type=chart_type,
    )


class VoiceChartStreamSplitter:
    """增量流式拆分口语朗读文本与围栏图表代码块的状态机。"""

    def __init__(self) -> None:
        self._mode: str = "normal"  # normal | header | body
        self._buf: str = ""
        self._fence_lang: str = ""

    def feed(self, chunk: str) -> tuple[str, list[ExtractedChart]]:
        """输入一段流式增量文本，返回（可立即朗读的纯口语文本, 已完整闭合的图表列表）。"""
        if not chunk:
            return "", []
        self._buf += chunk
        spoken_parts: list[str] = []
        charts: list[ExtractedChart] = []

        while self._buf:
            if self._mode == "normal":
                idx = self._buf.find("```")
                if idx != -1:
                    if idx > 0:
                        spoken_parts.append(self._buf[:idx])
                    self._buf = self._buf[idx + 3 :]
                    self._mode = "header"
                    self._fence_lang = ""
                    continue

                # 检查末尾是否有 1~2 个反引号（可能是下一个分片 ``` 的前缀），暂留缓冲
                hold = 0
                if self._buf.endswith("``"):
                    hold = 2
                elif self._buf.endswith("`"):
                    hold = 1

                if hold > 0:
                    emit_len = len(self._buf) - hold
                    if emit_len > 0:
                        spoken_parts.append(self._buf[:emit_len])
                        self._buf = self._buf[emit_len:]
                    break
                else:
                    spoken_parts.append(self._buf)
                    self._buf = ""
                    break

            elif self._mode == "header":
                nl_idx = self._buf.find("\n")
                brace_idx = self._buf.find("{")
                # 兼容 ```echarts\n{...} 或紧凑写法 ```echarts{...}
                cut_idx = -1
                keep_brace = False
                if nl_idx != -1 and (brace_idx == -1 or nl_idx < brace_idx):
                    cut_idx = nl_idx
                elif brace_idx != -1:
                    cut_idx = brace_idx
                    keep_brace = True

                if cut_idx == -1:
                    if len(self._buf) > 32:
                        # 异常超长头部，直接转入正文缓冲防死锁
                        self._fence_lang = self._buf.strip().lower()
                        self._buf = ""
                        self._mode = "body"
                    break

                self._fence_lang = self._buf[:cut_idx].strip().lower()
                self._buf = self._buf[cut_idx:] if keep_brace else self._buf[cut_idx + 1 :]
                self._mode = "body"

            elif self._mode == "body":
                close_idx = self._buf.find("```")
                if close_idx == -1:
                    break
                raw_code = self._buf[:close_idx]
                self._buf = self._buf[close_idx + 3 :]
                lang_token = (self._fence_lang.split()[0] if self._fence_lang else "").lower()
                if lang_token in _CHART_FENCE_LANGS:
                    extracted = parse_chart_json(raw_code)
                    if extracted is not None:
                        charts.append(extracted)
                self._mode = "normal"
                self._fence_lang = ""

        raw_spoken = "".join(spoken_parts).replace("**", "").replace(" | ", "，")
        cleaned_spoken = _SPOKEN_BULLET_RE.sub("", raw_spoken)
        return cleaned_spoken, charts

    def flush(self) -> tuple[str, list[ExtractedChart]]:
        """流结束时冲刷剩余缓冲区（兼容模型末尾漏写闭合 ``` 的容错提取）。"""
        spoken = ""
        charts: list[ExtractedChart] = []
        if self._mode == "normal":
            spoken = _SPOKEN_BULLET_RE.sub("", self._buf.replace("**", "").replace(" | ", "，"))
        elif self._mode == "body":
            lang_token = (self._fence_lang.split()[0] if self._fence_lang else "").lower()
            if lang_token in _CHART_FENCE_LANGS:
                extracted = parse_chart_json(self._buf)
                if extracted is not None:
                    charts.append(extracted)
        self._buf = ""
        self._mode = "normal"
        self._fence_lang = ""
        return spoken, charts
