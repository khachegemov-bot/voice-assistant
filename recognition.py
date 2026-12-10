"""Распознавание речи: модели (GigaAM v3 — русский, NVIDIA Parakeet — английский), определение языка
по голосу, потоковое распознавание без потерь слов и фоновая итоговая сверка.

Тяжёлые библиотеки (onnx-asr, ONNX Runtime) подключаются только при загрузке модели — поэтому логику
потокового распознавания можно проверять тестами с поддельной моделью (tests/test_stream.py)."""
import datetime as dt
import queue
import re
import threading
import time
from collections import deque

import numpy as np

from dsp import RATE, VAD_HOP, highpass, rms, speech_mask, split_at_pauses, squeeze_pauses
from paths import MODELS_DIR
from textproc import append_piece, is_filler, mend_seam, tidy, tokens_to_words


def log(*a):
    print(dt.datetime.now().strftime("%H:%M:%S"), *a, flush=True)


ASR_MODELS = {   # язык: (модель, квантизация)
    "ru": ("gigaam-v3-e2e-rnnt", "int8"),        # int8: в 4 раза меньше, на 20% быстрее, точность та же
    "en": ("nemo-parakeet-tdt-0.6b-v2", "int8"),
}
LANG_NAMES = {"ru": "Русский", "en": "English"}


class Recognizers:
    """Модели распознавания, загружаются при первом использовании."""

    THREADS = 3

    def __init__(self, on_status):
        self.models: dict = {}
        self.ts_models: dict = {}
        self.locks = {lang: threading.Lock() for lang in ASR_MODELS}
        self.on_status = on_status

    def get(self, lang: str):
        with self.locks[lang]:
            if lang not in self.models:
                self.on_status(f"Загружаю модель ({LANG_NAMES[lang]})…")
                name, quant = ASR_MODELS[lang]
                t = time.time()
                local = MODELS_DIR / name                     # в .exe модели лежат внутри сборки
                # 3 потока: у процессоров ноутбуков (2 быстрых ядра + 8 экономных) это в 2–3 раза быстрее,
                # чем «все ядра» по умолчанию — экономные ядра тормозят общую работу
                import onnx_asr
                import onnxruntime as ort
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = self.THREADS
                opts.inter_op_num_threads = 1
                self.models[lang] = onnx_asr.load_model(name, str(local) if local.is_dir() else None,
                                                        quantization=quant, sess_options=opts)
                self.ts_models[lang] = self.models[lang].with_timestamps()
                # первое распознавание после загрузки в несколько раз медленнее (ONNX готовит вычисления) —
                # делаем его сразу, чтобы первая диктовка не «подвисала»
                warm = np.random.default_rng(0).normal(0, 0.01, RATE * 2).astype(np.float32)
                self.ts_models[lang].recognize(warm, sample_rate=RATE)
                log(f"модель {name} загружена и прогрета за {time.time() - t:.1f} с")
                self.on_status(None)
            return self.models[lang]

    vad = None              # Silero VAD (задаёт App): громкость подстраиваем по голосу, а не по щелчкам
    VOICE_GATE = False      # приглушать отрезки без голоса — на проверке ухудшило точность (срезает края слов)

    def prepare(self, audio: np.ndarray) -> np.ndarray:
        """Громкость для распознавания. Раньше подстраивалась по самому громкому месту — щелчок клавиши
        оказывался громче тихого голоса, и голос оставался тихим. Теперь — по голосу (Silero VAD)."""
        if not len(audio):
            return audio
        mask = None
        if self.vad is not None and len(audio) >= RATE // 4:
            mask = speech_mask(self.vad.probs(audio), len(audio), pad=0.3)
            if not mask.any():
                mask = None
        if mask is not None:
            voice_rms = rms(audio[mask])
            gain = min(0.08 / max(voice_rms, 1e-6), 40)          # голос → комфортный уровень
            if self.VOICE_GATE:
                ramp = np.convolve(mask.astype(np.float32), np.ones(800) / 800, "same")   # плавно, без щелчков
                audio = audio * (0.15 + 0.85 * ramp)                # без голоса — тише в ~7 раз
        else:
            peak = np.percentile(np.abs(audio), 99.9)
            gain = min(0.5 / peak, 50) if peak > 0 else 1.0
        out = audio * gain
        return (np.tanh(out * 1.2) / 1.2).astype(np.float32)          # мягкий ограничитель вместо обрезания

    def recognize(self, lang: str, audio: np.ndarray) -> tuple[list[tuple[str, float]], float]:
        """Слова с временем начала каждого (в секундах) и уверенность модели (средний log-prob, ≤ 0)."""
        self.get(lang)
        audio = self.prepare(highpass(audio))
        r = self.ts_models[lang].recognize(audio, sample_rate=RATE)
        lp = getattr(r, "logprobs", None) or []
        return tokens_to_words(r.tokens or [], r.timestamps or []), (float(np.mean(lp)) if lp else -9.0)

    def recognize_words(self, lang: str, audio: np.ndarray) -> list[tuple[str, float]]:
        return self.recognize(lang, audio)[0]

    LANG_MARGIN = 0.05       # насколько одна модель должна быть увереннее другой, чтобы сменить язык
    # русская модель написала всё кириллицей — английский, только если английская модель увереннее хотя бы
    # на столько: на живой русской речи английская бывала увереннее до 0,1 (так «Сейчас твоя задача»
    # стало «That's just for the venture»), на английском с русским акцентом — от 0,2
    CYRILLIC_MARGIN = 0.2

    def detect_lang(self, audio: np.ndarray, guess: str, known: dict | None = None) -> tuple[str | None, dict]:
        """Язык речи по самому голосу, раскладка клавиатуры не важна. Русская модель на русской речи пишет
        кириллицей, на английской — латиницей (кроме сильного русского акцента): это главный признак.
        Сомнения решает уверенность моделей. Возвращает (язык или None — «пока непонятно», результаты моделей)."""
        res = dict(known or {})
        for lang in ("ru", "en"):
            if lang not in res:
                res[lang] = self.recognize(lang, audio)
        (ru_words, ru_lp), (en_words, en_lp) = res["ru"], res["en"]
        if not ru_words and not en_words:
            return None, res
        if not en_words:
            return "ru", res
        if not ru_words:
            return "en", res
        letters = re.findall(r"[^\W\d_]", " ".join(w for w, _ in ru_words))
        latin = sum(ch.isascii() for ch in letters) / len(letters) if letters else 0.0
        if latin > 0.5:
            return "en", res
        if letters and latin == 0:                   # всё кириллицей
            return ("en" if en_lp - ru_lp > self.CYRILLIC_MARGIN else "ru"), res
        if en_lp - ru_lp > self.LANG_MARGIN:
            return "en", res
        if ru_lp - en_lp > self.LANG_MARGIN:
            return "ru", res
        return None, res

    DOUBT_LP = -0.25         # английская модель на русской речи пишет бессмыслицу с такой уверенностью и ниже

    def doubtful(self, lang: str, words, lp: float) -> bool:
        """Похоже, речь не на этом языке: английская модель на русской речи молчит или пишет неуверенную
        бессмыслицу («No, this is part of the nature…»), русская на английской — латиницей."""
        if not words:
            return True
        if lang == "en":
            return lp < self.DOUBT_LP
        letters = re.findall(r"[^\W\d_]", " ".join(w for w, _ in words))
        return bool(letters) and sum(ch.isascii() for ch in letters) / len(letters) > 0.3


class StreamRecognizer:
    """Потоковое распознавание без потерь слов.

    Каждые ~0,8 с заново распознаём накопленный звук и засчитываем только слова,
    совпавшие в двух распознаваниях подряд. Законченные фразы отдаём наружу
    (on_commit), их звук выбрасываем по времени слов — поэтому слова никогда
    не режутся посередине. Незасчитанный «хвост» показываем вживую (on_live).
    """
    STEP = 0.8           # как часто перераспознаём, с
    LONG_PHRASE = 8      # фраза длиннее — отдаём частями по запятым
    MAX_BUFFER = 15      # столько звука без конца фразы — отдаём принудительно

    def __init__(self, asr: Recognizers, lang: str, on_commit, on_live, floor: float):
        self.asr, self.lang = asr, lang
        self.on_commit, self.on_live, self.floor = on_commit, on_live, floor
        self.buf = np.zeros(0, np.float32)
        self.decoded = 0
        self.prev: list[tuple[str, float]] = []
        self.levels: deque = deque(maxlen=300)
        self.keep_all = False                         # хранить весь звук записи (для итоговой сверки)
        self.all_audio: list = []
        self.vad_probs: list = []                     # вероятности голоса для всего звука (по 512 отсчётов)
        self.vad = None                               # Silero VAD (поток): отличает голос от шума
        self.voice_since_step = False                 # был ли голос с прошлого шага
        self.voice_samples = 0                        # сколько всего звучал голос
        self.detect = False                           # «Авто»: язык ещё уточняется по голосу
        self.auto = False                             # «Авто»: язык перепроверяется и по ходу записи
        self.switched = False                         # язык сменился посреди записи
        self.checked_at = 0                           # сколько голоса было при последней проверке языка
        self.voice_at_emit = 0                        # сколько голоса было при последнем засчитанном куске
        self.fast_step = None                         # чаще обновлять, пока буфер короткий (диктовка)
        self.offset = 0                               # с какого отсчёта всей записи начинается буфер
        self.last_word_at = 0.0                       # когда (с начала записи) прозвучало последнее засчитанное слово
        self.on_lang = lambda lang: None

    def feed(self, audio: np.ndarray):
        if len(audio):
            self.buf = np.concatenate([self.buf, audio])
            self.levels.append(rms(audio))
            if self.keep_all:
                self.all_audio.append(audio)
            if self.vad is not None:
                probs = self.vad.feed(audio)
                self.vad_probs.extend(probs)          # (и для лекций — где резать после фразы, см. _cut_after)
                voiced = sum(p >= 0.5 for p in probs)
                if voiced:
                    self.voice_since_step = True
                    self.voice_samples += voiced * 512

    def _quiet(self, audio: np.ndarray) -> bool:
        if self.vad is not None:                      # нейросеть: голос — по звучанию, а не по громкости
            return not self.voice_since_step
        noise = float(np.percentile(self.levels, 10)) * 2.5 if len(self.levels) > 20 else 0.0
        return rms(audio) < max(self.floor, noise)

    def _recognize(self, audio):
        return self._recognize_lp(audio)[0]

    def _recognize_lp(self, audio):
        try:
            return self.asr.recognize(self.lang, audio)
        except Exception as e:
            log("!! распознавание:", e)
            return [], -9.0

    def _check_lang(self, words, lp, quiet: bool) -> tuple[list, bool]:
        """«Авто»: сверяем язык по голосу, пока он не ясен. Возвращает (слова, можно ли засчитывать)."""
        heard = self.voice_samples / RATE
        if (heard < 0.8 and not quiet) or (not words and heard < 1.0):
            return words, False                       # мало голоса — ждём, ничего не засчитываем
        # (модель ничего не разобрала, а голос есть — тоже проверяем: английская на русской речи часто молчит,
        # и раньше язык так и не определялся — текста не было вовсе)
        try:
            lang, res = self.asr.detect_lang(self.buf, self.lang, {self.lang: (words, lp)})
        except Exception as e:
            log("!! определение языка:", e)
            self.detect = False
            return words, True
        final = heard >= 3 or quiet
        if lang is None and not final:
            return words, False                       # обе модели одинаково уверены — слушаем дальше
        self.detect = False
        self.checked_at = self.voice_samples
        if lang and lang != self.lang:
            log(f"язык по голосу: {LANG_NAMES[lang]} (а не {LANG_NAMES[self.lang]})")
            self.lang = lang
            self.prev = []                            # устойчивость слов считаем заново — другая модель
            self.on_lang(lang)
            return res[lang][0], False
        return words, True

    RECHECK = 3.0            # с голоса — не чаще перепроверяем язык по ходу записи (обе модели — двойная работа)

    def _doubtful(self, words, lp) -> bool:
        """«Авто»: похоже, человек перешёл на другой язык (см. Recognizers.doubtful)."""
        if self.voice_samples - self.checked_at < self.RECHECK * RATE or len(self.buf) < 2 * RATE:
            return False
        if not words:
            return self.voice_samples - self.voice_at_emit >= 1.5 * RATE
        return self.asr.doubtful(self.lang, words, lp)

    def _recheck_lang(self, words, lp) -> tuple[list, bool]:
        """Перепроверка языка посреди записи. Возвращает (слова, можно ли засчитывать)."""
        self.checked_at = self.voice_samples
        try:
            lang, res = self.asr.detect_lang(self.buf, self.lang, {self.lang: (words, lp)})
        except Exception as e:
            log("!! определение языка:", e)
            return words, True
        if not lang or lang == self.lang:
            return words, True
        if lang == "ru" and res["en"][0] and res["ru"][1] <= res["en"][1]:
            return words, True                        # английский с акцентом: кириллица, но русская модель не увереннее
        log(f"язык по голосу сменился: {LANG_NAMES[lang]} (был {LANG_NAMES[self.lang]})")
        self.lang = lang
        self.switched = True
        self.prev = []
        self.on_lang(lang)
        return res[lang][0], False

    def _drop(self, n: int):
        """Выбросить из буфера первые n отсчётов (помним, сколько выброшено, — чтобы знать время слов)."""
        n = max(0, min(n, len(self.buf)))
        self.buf = self.buf[n:]
        self.offset += n

    def _emit(self, words):
        if words:
            self.last_word_at = self.offset / RATE + words[-1][1]
            self.voice_at_emit = self.voice_samples
        text = tidy(" ".join(w for w, _ in words).strip())
        if text and not is_filler(text):
            self.on_commit(text)

    def _cut_after(self, last: float, dur: float) -> float:
        """Где резать звук после засчитанной фразы, если следующих слов модель ещё не слышала (last — начало
        последнего слова, с от начала буфера). Раньше — всегда «начало + 0,6 с»: длинное «слово» («ninety-five
        percent» модель пишет одним «95%») оставляло хвост, и он распознавался ещё раз — «95%. percent.».
        Теперь — в первой паузе после слова (по Silero VAD); нет паузы (речь сплошная) — по-старому, чтобы
        не отрезать начало следующего слова."""
        cut = min(dur, last + 0.6)
        if self.vad is None:
            return cut
        f0 = (self.offset + int(last * RATE)) // VAD_HOP
        f_end = (self.offset + len(self.buf)) // VAD_HOP
        probs = self.vad_probs
        for f in range(f0 + 2, min(f_end, len(probs)) - 2):
            if probs[f] < 0.5 and probs[f + 1] < 0.5 and probs[f + 2] < 0.5:    # ~0,1 с тишины
                return max(cut, min(dur, ((f + 1) * VAD_HOP - self.offset) / RATE))
        return cut

    @staticmethod
    def _norm(word: str) -> str:
        return re.sub(r"[^\w']", "", word.lower())

    def step(self):
        step = self.fast_step if self.fast_step and len(self.buf) < 6 * RATE else self.STEP
        if len(self.buf) - self.decoded < step * RATE:
            return
        quiet = self._quiet(self.buf[self.decoded:])
        self.voice_since_step = False
        if quiet and not self.prev:                   # тишина и дописывать нечего — не тратим процессор
            self._drop(len(self.buf) - RATE // 2)
            self.decoded = len(self.buf)
            return
        words, lp = self._recognize_lp(self.buf)
        may_commit = True
        if self.detect:
            words, may_commit = self._check_lang(words, lp, quiet)
        elif self.auto and self._doubtful(words, lp):
            words, may_commit = self._recheck_lang(words, lp)
        self.decoded = len(self.buf)
        dur = len(self.buf) / RATE

        stable = 0                                    # слова, совпавшие с прошлым распознаванием
        while stable < min(len(words), len(self.prev)) and \
                self._norm(words[stable][0]) == self._norm(self.prev[stable][0]):
            stable += 1

        upto = 0
        for i in range(stable - 1, -1, -1):           # до конца последней устоявшейся фразы
            if words[i][0][-1:] in ".?!":
                upto = i + 1
                break
        if not upto and quiet and words and stable == len(words):
            upto = len(words)                         # пауза в речи — отдаём всё
        if not upto and dur > self.LONG_PHRASE:       # длинная фраза — по запятой
            for i in range(stable - 3, 2, -1):
                if words[i][0].endswith((",", ";", ":")):
                    upto = i + 1
                    break
        if not upto and dur > self.MAX_BUFFER and stable > 3:
            upto = stable - 2
        if not may_commit:
            upto = 0

        if upto:
            rest = words[upto:]
            # модель ставит время слова чуть позже его настоящего начала — режем с запасом 0,25 с,
            # но не раньше последнего засчитанного слова (иначе оно попадёт в текст дважды)
            if rest:
                cut = max(words[upto - 1][1] + 0.15, rest[0][1] - 0.25)
            else:
                cut = self._cut_after(words[upto - 1][1], dur)
            cut = max(0.0, cut)
            self._emit(words[:upto])
            self._drop(int(cut * RATE))
            self.decoded = len(self.buf)
            self.prev = [(w, t - cut) for w, t in rest]
        else:
            self.prev = words
            if not words and dur > 5:                 # долго ничего не распознаётся — шум/музыка
                self._drop(len(self.buf) - RATE)
                self.decoded = len(self.buf)
        self.on_live(re.sub(r"[.…]+$", "", " ".join(w for w, _ in self.prev)))

    def will_final_pass(self) -> bool:
        return self.keep_all          # диктовка: итоговая сверка любой длины (идёт в фоне — см. Finalizer)

    def finish(self):
        """Конец записи: дораспознаём всё, что осталось, целиком.
        Если запись пойдёт на итоговую сверку целиком — хвост отдельно не распознаём (лишняя работа)."""
        if self.will_final_pass():
            self.buf = np.zeros(0, np.float32)
            self.prev = []
            return
        if len(self.buf) > RATE * 0.3 and (self.prev or not self._quiet(self.buf)):
            words = self._recognize(self.buf)
            if words:
                self._emit(words)
        self.buf = np.zeros(0, np.float32)
        self.prev = []
        self.on_live("")


class Finalizer:
    """Итоговая сверка, которая идёт в фоне прямо во время диктовки.

    Потоковое распознавание показывает слова сразу, но режет речь на куски — на стыках рвутся фразы
    и появляются лишние точки. Поэтому готовые куски записи (12–20 с, разрезанные в паузах) распознаются
    заново целиком, с укороченными паузами (на длинной тишине модель теряет слова). После «стоп»
    остаётся дораспознать только хвост — ждать почти не приходится, какой бы длинной ни была диктовка."""
    SEG_MIN, SEG_MAX = 12, 20
    # паузы внутри куска сжимаем до стольких секунд: на долгой паузе-раздумье модель ставит точку посреди
    # фразы (0,35 с → 0,25 с: на стенде пунктуации лишних точек вдвое меньше, слова те же)
    PAUSE = 0.25

    def __init__(self, asr: "Recognizers", sr: StreamRecognizer):
        self.asr, self.sr = asr, sr
        self.pos = 0                                  # столько отсчётов уже сверено
        self.text = ""
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.limit = 0                                # >0 — сверять звук только до этого отсчёта (стоп-слово)
        self.seams: dict[int, list[str]] = {}         # стык → слова вокруг него (см. _heard_at)
        self.spec = None                              # (откуда, докуда, текст) — хвост, распознанный в паузе
        self.spec_job = None                          # (откуда, докуда) — какой хвост распознаётся сейчас
        self.spec_ready = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True, name="finalizer")

    def start(self):
        self.thread.start()

    def _audio(self) -> np.ndarray:
        parts = list(self.sr.all_audio)
        return np.concatenate(parts) if parts else np.zeros(0, np.float32)

    def _piece(self, audio: np.ndarray, start: int) -> str:
        hop = VAD_HOP
        probs = self.sr.vad_probs[start // hop:(start + len(audio) + hop - 1) // hop]
        audio = squeeze_pauses(audio, probs, keep=self.PAUSE)
        lang = self.sr.lang
        if getattr(self.sr, "switched", False):       # язык менялся посреди записи — у куска может быть другой
            words, lp = self.asr.recognize(lang, audio)
            if self.asr.doubtful(lang, words, lp):    # вторую модель — только если первая явно не та
                new, res = self.asr.detect_lang(audio, lang, {lang: (words, lp)})
                words = res[new or lang][0]
        else:
            words = self.asr.recognize_words(lang, audio)
        piece = tidy(" ".join(w for w, _ in words).strip())
        return "" if not piece or is_filler(piece) else piece

    SEAM = 4                 # с звука по обе стороны стыка кусков — модель слышит, продолжается ли там фраза

    def _heard_at(self, audio: np.ndarray, cut: int) -> list[str]:
        """Слова вокруг стыка, распознанные одним куском. Запоминаем: стык с хвостом записи распознаётся
        в фоне, пока человек ещё говорит, — после «стоп» на это не тратится время."""
        if cut not in self.seams:
            lo = max(0, cut - self.SEAM * RATE)
            lo -= lo % VAD_HOP
            hi = min(len(audio), cut + self.SEAM * RATE)
            self.seams[cut] = self._piece(audio[lo:hi], lo).split()
        return self.seams[cut]

    def _joined(self, text: str, audio: np.ndarray, start: int, end: int) -> str:
        """text + кусок записи audio[start:end]. Стык с прошлым куском выверяем: точка и заглавная там —
        только если модель ставит их, слыша обе стороны стыка (см. mend_seam)."""
        piece = self._piece(audio[start:end], start)
        if not piece:
            return text
        mended = None
        if text.strip() and start:
            try:
                mended = mend_seam(text, piece, self._heard_at(audio, start))
            except Exception as e:
                log("!! стык кусков:", e)
        if mended:
            text, piece = mended
        return append_piece(text, piece, self.sr.lang, keep_case=bool(mended))

    def _add(self, audio: np.ndarray, start: int, end: int):
        self.text = self._joined(self.text, audio, start, end)

    def _tail(self, audio: np.ndarray, pos: int, text: str) -> str:
        """text + весь хвост записи после pos (хвост — 1–2 куска)."""
        for part in split_at_pauses(audio[pos:], self.SEG_MIN, self.SEG_MAX, self.sr.vad_probs[pos // VAD_HOP:]):
            text = self._joined(text, audio, pos, pos + len(part))
            pos += len(part)
        return text

    QUIET = 0.4              # с тишины в конце записи — распознаём хвост заранее (см. _speculate)
    ADOPT_MIN = 4            # с — хвост, распознанный в паузе, засчитываем готовым куском, если заговорили снова

    def _adopt(self) -> bool:
        """Человек заговорил снова — хвост, распознанный в паузе, не выбрасываем, а засчитываем готовым куском
        (разрез — ровно в паузе). Тогда после «стоп» остаётся распознать только сказанное после неё."""
        spec = self.spec
        if spec and spec[0] == self.pos and spec[1] - spec[0] >= self.ADOPT_MIN * RATE:
            self.text, self.pos = spec[2], spec[1]
            return True
        return False

    def _voice_in(self, start: int, end: int) -> bool:
        return any(p >= 0.5 for p in self.sr.vad_probs[start // VAD_HOP:end // VAD_HOP + 1])

    def _spec_job(self, audio: np.ndarray):
        """Пора ли распознать хвост заранее: человек замолчал, а хвост с прошлого раза изменился.
        Возвращает (откуда, докуда) или None."""
        probs = self.sr.vad_probs
        quiet = int(self.QUIET * RATE) // VAD_HOP
        end = min(len(audio), len(probs) * VAD_HOP)
        if len(probs) < quiet or any(p >= 0.5 for p in probs[-quiet:]) or not self._voice_in(self.pos, end):
            return None                               # ещё говорит или хвост пустой
        # пауза настоящая, только если и громкость упала: очень тихие слова Silero иногда не слышит, и разрез
        # приходился прямо на них — слова терялись («…почти готова, [осталось оформить отчёт]»)
        voiced = np.repeat(np.asarray(probs[self.pos // VAD_HOP:end // VAD_HOP]) >= 0.5, VAD_HOP)
        tail = audio[self.pos:self.pos + len(voiced)]
        if not voiced.any() or rms(audio[end - quiet * VAD_HOP:end]) > 0.5 * rms(tail[voiced[:len(tail)]]):
            return None
        job = self.spec_job
        if job and job[0] == self.pos and not self._voice_in(job[1], end):
            return None                               # с прошлого раза голоса не было — хвост тот же
        return self.pos, end

    def _speculate(self, audio: np.ndarray, job: tuple[int, int], text: str):
        """Человек замолчал — распознаём хвост заранее: обычно после паузы он и нажимает «стоп» (или это пауза
        после стоп-слова). Если после неё голоса не было — после «стоп» текст готов сразу.
        Идёт без блокировки: «стоп» не ждёт эту работу, если она уже не пригодится (снова заговорили)."""
        pos, end = job
        try:
            self.spec = (pos, end, self._tail(audio[:end], pos, text))
        except Exception as e:
            log("!! хвост заранее:", e)
        finally:
            self.spec_ready.set()

    def _loop(self):
        while not self.done.wait(0.25):
            if self.sr.detect:                        # язык ещё не определён — ждём
                continue
            spec = None
            with self.lock:
                audio = self._audio()
                if self.spec and self.spec[0] == self.pos and self._voice_in(self.spec[1], len(audio)):
                    self._adopt()
                if len(audio) - self.pos >= (self.SEG_MAX + 1) * RATE:      # готов очередной кусок
                    window = audio[self.pos:self.pos + (self.SEG_MAX + 1) * RATE]
                    cut = self.pos + len(split_at_pauses(window, self.SEG_MIN, self.SEG_MAX,
                                                         self.sr.vad_probs[self.pos // VAD_HOP:])[0])
                    cut -= cut % 512                  # по сетке Silero VAD
                    try:
                        self._add(audio, self.pos, cut)
                    except Exception as e:
                        log("!! фоновая сверка:", e)
                    self.pos = cut
                    continue
                try:                                  # кусок ещё не готов — стык и хвост заранее
                    if self.pos and self.pos not in self.seams and len(audio) >= self.pos + self.SEAM * RATE:
                        self._heard_at(audio, self.pos)
                    job = self._spec_job(audio)
                    if job:
                        self.spec_job, spec = job, (audio, job, self.text)
                        self.spec_ready.clear()
                except Exception as e:
                    log("!! фоновая сверка хвоста:", e)
            if spec:
                self._speculate(*spec)                # без блокировки — см. _speculate

    MAX_TAIL = 45            # с — если сверка отстала сильнее (процессор занят другой программой), не ждём

    def finish(self) -> str | None:
        """Стоп: дождаться фоновой работы и дораспознать хвост. None — сверка слишком отстала:
        лучше сразу вставить живой текст, чем заставлять ждать."""
        self.done.set()
        with self.lock:
            audio = self._audio()
            job = self.spec_job
            after = job is not None and self._voice_in(job[1], len(audio))
            if job and job[0] == self.pos and (not after or job[1] - job[0] >= self.ADOPT_MIN * RATE):
                # хвост распознаётся (или уже распознан) в паузе перед «стоп» — ждём его, а не распознаём
                # заново. Голоса после паузы не было — это весь текст (если там было стоп-слово, оно в нём
                # последнее, его уберёт strip_stop_word); был — дораспознаём только сказанное после паузы
                self.spec_ready.wait(30)
                spec = self.spec
                if spec and spec[:2] == job:
                    if not after:
                        # то, что после паузы, всё равно дослушиваем (обычно это тишина — почти бесплатно):
                        # вдруг там было тихое слово, которое не заметил Silero
                        self.text = self._joined(spec[2], audio, spec[1], len(audio)) \
                            if len(audio) - spec[1] > 0.2 * RATE else spec[2]
                        self.pos = len(audio)
                        return self.text
                    self._adopt()
            if self.limit > self.pos:                 # звук после стоп-слова (и само слово) не нужен
                audio = audio[:self.limit]
            if len(audio) - self.pos > self.MAX_TAIL * RATE:
                log(f"сверка отстала на {(len(audio) - self.pos) / RATE:.0f} с — вставляю живой текст")
                return None
            self.text = self._tail(audio, self.pos, self.text)
            self.pos = len(audio)
            return self.text


def run_stream(audio_q: queue.Queue, sr: StreamRecognizer, alive, skip_samples: int = 0):
    """Кормит распознаватель звуком из очереди, пока не придёт None или alive() не станет False."""
    while True:
        try:
            item = audio_q.get(timeout=0.5)
        except queue.Empty:
            if not alive():
                break
            continue
        pieces, end = [item], item is None
        while not end:
            try:
                nxt = audio_q.get_nowait()
            except queue.Empty:
                break
            pieces.append(nxt)
            end = nxt is None
        audio = np.concatenate([p for p in pieces if p is not None] or [np.zeros(0, np.float32)])
        if skip_samples:
            cut = min(skip_samples, len(audio))
            audio, skip_samples = audio[cut:], skip_samples - cut
        sr.feed(audio)
        if end or not alive():
            break
        sr.step()
    sr.finish()
