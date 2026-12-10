"""Перевод лекции по ходу — субтитры. Без тяжёлых зависимостей: переводчик передаётся функцией, поэтому
очередь можно проверять тестами с поддельным переводчиком (tests/test_live_translation.py)."""
import bisect
import datetime as dt
import threading
import time

from textproc import split_sentences


def log(*a):
    print(dt.datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def assign_segments(segments: list[tuple[str, str]], sources: list[str]) -> list[str]:
    """Ответ Google — куски (перевод, оригинал) — разложить по нашим предложениям (их слали одной строкой
    через пробел). Google режет текст на предложения сам, обычно так же; если он разрезал наше предложение
    на два — оба куска достаются ему, если склеил два наших в один — перевод у первого, у второго пусто."""
    starts, pos = [], 0
    for s in sources:
        starts.append(pos)
        pos += len(s) + 1
    total = sum(len(orig) for _tr, orig in segments)
    if abs(total - (pos - 1)) > max(3, len(sources)):          # ответ не сходится с запросом — не раскладываем
        return [" ".join(tr.strip() for tr, _o in segments).strip()] + [""] * (len(sources) - 1)
    out = [""] * len(sources)
    pos = 0
    for tr, orig in segments:
        start = pos + len(orig) - len(orig.lstrip())
        i = max(0, bisect.bisect_right(starts, start) - 1)
        out[i] = (out[i] + " " + tr.strip()).strip()
        pos += len(orig)
    return out


class LiveTranslation:
    """Перевод лекции целыми предложениями, по ходу. Обрывки фраз по отдельности не переводим — иначе выходит
    «Ему надрают задницу. на 95%. процент.»:
      • законченное предложение (с точкой) переводится сразу;
      • если потом оказалось, что точка была ложной (следующий кусок продолжил фразу), — предложение
        переводится заново целиком, и перевод в окне заменяется;
      • незаконченный хвост ждёт конца фразы, а если он длинный и не меняется TAIL_WAIT с — переводим черновик
        (субтитры не замирают на длинных фразах), потом его заменит перевод целого предложения.
    Готовые предложения уходят одним запросом (до BATCH знаков) — Google всё равно переводит каждое отдельно,
    а запросов меньше — реже «слишком много запросов». Распознавание и окошко перевод не ждут."""
    BATCH = 1500             # знаков в одном запросе, не больше
    TAIL_WAIT = 2.0          # с — столько ждём, пока незаконченная фраза договорится, прежде чем переводить черновик
    TAIL_WORDS = 6           # короткий хвост черновиком не переводим — дождёмся конца фразы

    def __init__(self, translate_parts, on_update, postprocess=lambda s: s):
        self.translate_parts = translate_parts      # list[str] -> list[str]: перевод каждого предложения
        self.on_update, self.postprocess = on_update, postprocess
        self.text = ""                               # весь английский текст лекции (собран из кусков)
        self.changed_at = time.time()
        self.done: dict[str, str | None] = {}        # английское предложение → перевод (None — не перевелось)
        self.failed = False                          # что-то не перевелось — в конце переведём весь текст заново
        self.busy = False
        self.flush = False                           # пауза или конец: переводим и незаконченный хвост
        self.closed = False
        self.cond = threading.Condition()
        threading.Thread(target=self._loop, daemon=True, name="live-translation").start()

    def update(self, text: str):
        """Весь английский текст лекции — после каждого засчитанного куска."""
        with self.cond:
            if text != self.text:
                self.text, self.changed_at = text, time.time()
                self.cond.notify_all()

    def _split(self) -> tuple[list[str], str]:
        """Законченные предложения и незаконченный хвост."""
        sents = split_sentences(self.text)
        if sents and not sents[-1].rstrip(" »\"')").endswith((".", "?", "!", "…")):
            return sents[:-1], sents[-1]
        return sents, ""

    def view(self) -> tuple[str, str]:
        """(перевод, ещё не переведённый английский) — для окошка."""
        with self.cond:
            sents, tail = self._split()
            ru, rest = [], []
            for s in sents + ([tail] if tail else []):
                if not rest and s in self.done and self.done[s] is not None:
                    if self.done[s]:                 # пусто — Google склеил его с предыдущим, перевод там
                        ru.append(self.done[s])
                else:
                    rest.append(s)                   # не переведено (или не перевелось) — видно английский
            return " ".join(ru), " ".join(rest)

    @property
    def ru(self) -> str:
        return self.view()[0]

    def pending_text(self) -> str:
        return self.view()[1]

    def _todo(self) -> list[str]:
        sents, tail = self._split()
        if tail and (self.flush or self.closed or (len(tail.split()) >= self.TAIL_WORDS
                                                   and time.time() - self.changed_at >= self.TAIL_WAIT)):
            sents = sents + [tail]
        todo, size = [], 0
        for s in sents:
            if s in self.done:
                if todo:
                    break                            # только подряд идущие — порядок перевода = порядок речи
                continue
            if todo and size + len(s) > self.BATCH:
                break
            todo.append(s)
            size += len(s) + 1
        return todo

    def _loop(self):
        while True:
            with self.cond:
                while True:
                    batch = self._todo()
                    if batch or (self.closed and not self.busy):
                        break
                    self.cond.wait(0.3)              # проснёмся и сами: хвост мог «дозреть» до черновика
                if not batch:
                    return
                self.busy = True
            try:
                parts = self.translate_parts(batch)
                parts = [self.postprocess(p) for p in parts] + [""] * (len(batch) - len(parts))
            except Exception as e:
                log("!! перевод по ходу:", e)
                parts, self.failed = [None] * len(batch), True
            with self.cond:
                self.done.update(zip(batch, parts, strict=True))
                self.busy = False
                self.cond.notify_all()
            try:
                self.on_update()
            except Exception as e:
                log("!! субтитры:", e)

    def _wait(self, timeout: float):
        deadline = time.time() + timeout
        while (self._todo() or self.busy) and time.time() < deadline:
            self.cond.wait(0.2)

    def wait_idle(self, timeout: float = 10) -> str:
        """Пауза: перевести всё сказанное (и незаконченную фразу) и вернуть перевод. Очередь не закрывается —
        после паузы запись может продолжиться."""
        with self.cond:
            self.flush = True
            self.cond.notify_all()
            self._wait(timeout)
            self.flush = False
            return self.view()[0]

    def finish(self, timeout: float = 60) -> str | None:
        """Конец лекции: дождаться перевода всего текста. None — что-то не перевелось (переведём заново)."""
        with self.cond:
            self.closed = True
            self.cond.notify_all()
            self._wait(timeout)
            ok = not (self.failed or self._todo() or self.busy)
            return self.view()[0] if ok else None
