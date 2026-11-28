"""JSON 词典加载、占位符格式化与语言热切换信号中心。"""

from __future__ import annotations

import json
import string
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

TranslationCallback = Callable[[str, str], None]


class TranslationFormatError(ValueError):
    """翻译占位符与调用参数不匹配。"""


class LanguageChangedSignal:
    """不依赖 Qt 事件循环的语言变更信号中心。"""

    def __init__(self) -> None:
        self._callbacks: list[TranslationCallback] = []
        self._lock = threading.RLock()

    def connect(self, callback: TranslationCallback) -> TranslationCallback:
        """注册回调并返回原回调，便于装饰器或断开。"""
        with self._lock:
            if callback not in self._callbacks:
                self._callbacks.append(callback)
        return callback

    def disconnect(self, callback: TranslationCallback) -> None:
        """按回调相等性移除；新取得的同一绑定方法也可正确断开。"""
        with self._lock:
            self._callbacks = [
                registered for registered in self._callbacks if registered != callback
            ]

    def emit(self, old_language: str, new_language: str) -> None:
        """向当前快照中的所有监听者发送语言变更。"""
        with self._lock:
            callbacks = tuple(self._callbacks)
        for callback in callbacks:
            callback(old_language, new_language)

    def clear(self) -> None:
        """清空监听者，供窗口销毁或测试回收。"""
        with self._lock:
            self._callbacks.clear()


def placeholders(value: str) -> frozenset[str]:
    """提取 `str.format` 命名占位符。"""
    found: set[str] = set()
    for _, field_name, _, _ in string.Formatter().parse(value):
        if field_name:
            root_name = field_name.split(".", maxsplit=1)[0].split("[", maxsplit=1)[0]
            found.add(root_name)
    return frozenset(found)


def _normalize_locale_name(language: str) -> str:
    normalized = language.strip().replace("-", "_")
    aliases = {
        "zh": "zh_CN",
        "zh_Hans": "zh_CN",
        "zh_hans": "zh_CN",
        "schinese": "zh_CN",
        "en": "en_US",
        "english": "en_US",
    }
    return aliases.get(normalized, aliases.get(normalized.casefold(), normalized))


class Translator:
    """支持运行扩展词典和实时语言切换的翻译器。"""

    def __init__(
        self,
        *,
        locale_dir: Path | None = None,
        language: str = "zh_CN",
        fallback_language: str = "zh_CN",
    ) -> None:
        self.locale_dir = locale_dir or Path(__file__).with_name("locales")
        self.fallback_language = _normalize_locale_name(fallback_language)
        self.language = _normalize_locale_name(language)
        self.language_changed = LanguageChangedSignal()
        self._dictionaries: dict[str, dict[str, str]] = {}
        self._lock = threading.RLock()
        self.reload()

    def reload(self) -> None:
        """重新读取 locales 目录中的所有 JSON 词典。"""
        loaded: dict[str, dict[str, str]] = {}
        if self.locale_dir.is_dir():
            for path in sorted(self.locale_dir.glob("*.json"), key=lambda item: item.name):
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError(f"无法读取翻译词典 {path}：{exc}") from exc
                if not isinstance(raw, Mapping):
                    raise ValueError(f"翻译词典根节点必须是对象：{path}")
                dictionary: dict[str, str] = {}
                for key, value in raw.items():
                    if not isinstance(key, str) or not isinstance(value, str):
                        raise ValueError(f"翻译词典必须使用字符串键和值：{path}")
                    dictionary[key] = value
                loaded[_normalize_locale_name(path.stem)] = dictionary
        with self._lock:
            self._dictionaries = loaded

    def register_dictionary(self, language: str, entries: Mapping[str, str]) -> None:
        """注册或合并运行时扩展词典。"""
        normalized = _normalize_locale_name(language)
        with self._lock:
            current = self._dictionaries.setdefault(normalized, {})
            current.update({str(key): str(value) for key, value in entries.items()})

    @property
    def available_languages(self) -> tuple[str, ...]:
        """返回当前已加载语言排序结果。"""
        with self._lock:
            return tuple(sorted(self._dictionaries))

    def set_language(self, language: str) -> None:
        """切换语言并发出变更信号。"""
        normalized = _normalize_locale_name(language)
        with self._lock:
            if normalized not in self._dictionaries:
                raise ValueError(f"语言未注册：{language}")
            old_language = self.language
            if old_language == normalized:
                return
            self.language = normalized
        self.language_changed.emit(old_language, normalized)

    def has_key(self, key: str) -> bool:
        """判断当前语言是否存在指定键。"""
        with self._lock:
            return key in self._dictionaries.get(self.language, {})

    def text(self, key: str, **values: Any) -> str:
        """翻译并格式化一条文本；缺失时回退简体中文。"""
        with self._lock:
            current = self._dictionaries.get(self.language, {})
            fallback = self._dictionaries.get(self.fallback_language, {})
            template = current.get(key, fallback.get(key, key))
        try:
            return template.format(**values)
        except (KeyError, IndexError, ValueError) as exc:
            raise TranslationFormatError(f"翻译键 {key!r} 的占位符与调用参数不匹配：{exc}") from exc

    def __call__(self, key: str, **values: Any) -> str:
        return self.text(key, **values)


_default_translator: Translator | None = None
_default_lock = threading.Lock()


def get_translator() -> Translator:
    """返回进程级默认翻译器。"""
    global _default_translator
    with _default_lock:
        if _default_translator is None:
            _default_translator = Translator()
        return _default_translator


def tr(key: str, **values: Any) -> str:
    """通过默认翻译器获取文本。"""
    return get_translator().text(key, **values)
