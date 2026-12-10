"""Язык по голосу с поддельными моделями: что ответили русская и английская модели → какой язык выбран.
Уверенности взяты с живых записей и стенда (tools/en_bench.py) — раскладка клавиатуры роли не играет."""
import numpy as np
import pytest

from recognition import Recognizers


class FakeRecognizers(Recognizers):
    def __init__(self, ru, en):
        super().__init__(lambda m: None)
        self.answers = {"ru": ru, "en": en}

    def recognize(self, lang, audio):
        text, lp = self.answers[lang]
        return [(w, 0.1 * i) for i, w in enumerate(text.split())], lp


AUDIO = np.zeros(16000, np.float32)


@pytest.mark.parametrize("ru, en, expected", [
    # русская речь: английская модель бывает чуть увереннее (живая запись при английской раскладке)
    (("Да, сейчас твоя задача", -0.249), ("That's just for the venture.", -0.147), "ru"),
    (("Да, сейчас твоя задача", -0.228), ("That's just for the nature.", -0.201), "ru"),
    (("Сегодня я хочу", -0.036), ("Say go do ya", -0.457), "ru"),
    # английская речь: русская модель пишет латиницей
    (("Hello I want to creat a webside", -0.07), ("Hello, I want to create a website", -0.082), "en"),
    # английский с сильным русским акцентом: русская модель пишет кириллицей, но заметно менее уверенно
    (("Айан ту креат.", -0.36), ("I want to create", -0.09), "en"),
    (("А Юн.", -0.566), ("And you", -0.35), "en"),
    (("YouTube видео About", -0.216), ("I'm working on YouTube", -0.468), "en"),   # больше половины — латиница
    # одна из моделей ничего не услышала
    (("", -9.0), ("I need to buy", -0.1), "en"),
    (("Купи хлеб", -0.1), ("", -9.0), "ru"),
])
def test_detect_lang(ru, en, expected):
    for guess in ("ru", "en"):                        # с чего начали — не важно
        lang, _ = FakeRecognizers(ru, en).detect_lang(AUDIO, guess)
        assert lang == expected, (ru, en, guess)


def test_nothing_heard():
    assert FakeRecognizers(("", -9.0), ("", -9.0)).detect_lang(AUDIO, "en")[0] is None


# ── смена языка посреди диктовки ──

from dsp import RATE  # noqa: E402
from recognition import StreamRecognizer  # noqa: E402
from test_stream import OFFSET, SCALE, FakeVAD, script  # noqa: E402


class MixedASR(Recognizers):
    """Как настоящие модели: русская пишет английскую речь латиницей, английская на русской речи молчит."""

    def __init__(self, words):
        super().__init__(lambda m: None)
        self.words = words

    def recognize(self, lang, audio):
        if not len(audio):
            return [], -9.0
        start = round((float(audio[0]) - OFFSET) * SCALE) / RATE
        end = start + len(audio) / RATE
        heard = [(w, t0 - start + 0.08) for w, t0, t1 in self.words if t0 >= start - 0.01 and t1 <= end]
        if lang == "en":
            heard = [h for h in heard if h[0][0].isascii()]
        return heard, (-0.1 if heard else -9.0)


@pytest.mark.parametrize("sentences, start", [
    (["Hello my friend, how are you today?", "Сегодня я хочу рассказать о своих планах на неделю.",
      "В понедельник нужно закончить отчёт по проекту."], "ru"),
    (["Сегодня я хочу рассказать о своих планах на неделю.", "В понедельник нужно закончить отчёт.",
      "Hello my friend, how are you today?", "Please send me the report by Friday morning."], "ru"),
    (["Сегодня я хочу рассказать о своих планах на неделю.", "В понедельник нужно закончить отчёт."], "en"),
])
def test_language_switch_mid_dictation(sentences, start):
    words = script(sentences)
    total = int((words[-1][2] + 1.5) * RATE)
    audio = (np.arange(total) / SCALE + OFFSET).astype(np.float32)
    committed, langs = [], []
    sr = StreamRecognizer(MixedASR(words), start, committed.append, lambda tail: None, floor=0.0)
    sr.vad = FakeVAD(words)
    sr.detect = sr.auto = True
    sr.on_lang = langs.append
    for i in range(0, total, 800):
        sr.feed(audio[i:i + 800])
        sr.step()
    sr.finish()
    assert " ".join(committed) == " ".join(sentences)
