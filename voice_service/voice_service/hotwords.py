"""热词表与同音替换工具（供本地 Paraformer 与远程 ASR 共同使用）。"""

from __future__ import annotations

from pathlib import Path


def load_hotwords(path: str) -> tuple[list[str], dict[str, str]]:
    """读取热词文件：每行一个词，# 开头为注释；“错词=>正词”表示识别后替换（处理同音词）。"""
    p = Path(path)
    if not path or not p.exists():
        return [], {}
    words: list[str] = []
    corrections: dict[str, str] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if "=>" in line:
            wrong, right = (s.strip() for s in line.split("=>", 1))
            if wrong and right:
                corrections[wrong] = right
                words.append(right)
            continue
        words.append(line)
    return list(dict.fromkeys(words)), corrections


def apply_corrections(text: str, corrections: dict[str, str]) -> str:
    """按替换表修正同音误识别，长词优先。"""
    for wrong in sorted(corrections, key=len, reverse=True):
        text = text.replace(wrong, corrections[wrong])
    return text
