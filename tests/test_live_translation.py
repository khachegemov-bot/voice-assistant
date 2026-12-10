"""Перевод лекции по ходу (субтитры) с поддельным переводчиком: целые предложения, а не обрывки; перевод
заново, если фраза продолжилась после ложной точки; черновик длинной незаконченной фразы; склейка готовых
предложений в один запрос; разбор ответа Google по предложениям."""
import threading
import time

from live_translation import LiveTranslation, assign_segments
from textproc import append_piece


class FakeTranslator:
    def __init__(self, delay=0.0, fail_on=None):
        self.delay, self.fail_on = delay, fail_on
        self.calls: list[list[str]] = []

    def __call__(self, batch):
        self.calls.append(list(batch))
        time.sleep(self.delay)
        if self.fail_on and any(self.fail_on in s for s in batch):
            raise OSError("нет сети")
        return [f"[{s}]" for s in batch]


def feed(live, pieces, pause=0.0):
    text = ""
    for p in pieces:
        text = append_piece(text, p, commands=False)
        live.update(text)
        time.sleep(pause)
    return text


def wait_for(cond, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        time.sleep(0.02)


def test_whole_sentences_not_fragments():
    """«He's getting his ass kicked.» + «for 95%.» → одно предложение, а не два обрывка (как было: «на 95%.»)."""
    tr = FakeTranslator()
    live = LiveTranslation(tr, lambda: None)
    feed(live, ["He's getting his ass kicked.", "for 95%.", "And then he gives up."], pause=0.15)
    assert live.finish(5) == "[He's getting his ass kicked, for 95%.] [And then he gives up.]"


def test_false_period_is_translated_again():
    """Сначала «He gives up.» переводится сразу; потом пришло «over.» — фраза продолжилась, переводим её заново."""
    tr = FakeTranslator()
    live = LiveTranslation(tr, lambda: None)
    feed(live, ["He gives up."])
    wait_for(lambda: live.view()[0])
    assert live.view() == ("[He gives up.]", "")
    feed(live, ["He gives up.", "over."])
    wait_for(lambda: live.view()[0] == "[He gives up, over.]")
    assert live.view() == ("[He gives up, over.]", "")


def test_unfinished_sentence_waits():
    gate = threading.Event()
    tr = FakeTranslator()
    live = LiveTranslation(lambda b: gate.wait(5) and tr(b), lambda: None)
    feed(live, ["So for these last four years when everything was going wrong,"])
    time.sleep(0.3)
    assert tr.calls == []                                # конца фразы нет — не переводим обрывок
    assert live.view() == ("", "So for these last four years when everything was going wrong,")
    gate.set()


def test_long_unfinished_sentence_gets_a_draft():
    """Длинная незаконченная фраза не меняется TAIL_WAIT с — переводим черновик, потом заменяем целой фразой."""
    tr = FakeTranslator()
    live = LiveTranslation(tr, lambda: None)
    live.TAIL_WAIT = 0.3
    feed(live, ["So for these last four years when everything was going wrong,"])
    wait_for(lambda: live.view()[0])
    assert live.view()[0] == "[So for these last four years when everything was going wrong,]"
    feed(live, ["So for these last four years when everything was going wrong,", "I kept going."])
    wait_for(lambda: "kept" in live.view()[0])
    assert live.view() == ("[So for these last four years when everything was going wrong, I kept going.]", "")


def test_ready_sentences_go_in_one_request():
    tr = FakeTranslator(delay=0.3)
    live = LiveTranslation(tr, lambda: None)
    feed(live, ["First."])
    time.sleep(0.1)                                      # первый запрос уже идёт
    feed(live, ["First.", "A.", "B.", "C."])
    assert live.finish(5) == "[First.] [A.] [B.] [C.]"
    assert tr.calls == [["First."], ["A.", "B.", "C."]]


def test_big_backlog_split_into_requests():
    tr = FakeTranslator(delay=0.2)
    live = LiveTranslation(tr, lambda: None)
    feed(live, ["x."])
    time.sleep(0.05)
    feed(live, ["x."] + [f"Y{i} " + "y" * 397 + "." for i in range(10)])   # разные предложения с заглавной
    live.finish(10)
    assert all(sum(len(s) for s in batch) <= LiveTranslation.BATCH + len(batch) for batch in tr.calls)
    assert sum(len(batch) for batch in tr.calls) == 11


def test_pause_translates_unfinished_but_keeps_going():
    tr = FakeTranslator()
    live = LiveTranslation(tr, lambda: None)
    feed(live, ["One.", "And then"])
    assert live.wait_idle(5) == "[One.] [And then]"       # на паузе — и незаконченную фразу (для файла)
    feed(live, ["One.", "And then", "two."])
    assert live.finish(5) == "[One.] [And then two.]"


def test_failure_means_translate_everything_again():
    live = LiveTranslation(FakeTranslator(fail_on="Two"), lambda: None)
    feed(live, ["One.", "Two.", "Three."], pause=0.1)
    assert live.finish(5) is None
    assert "Two." in live.view()[1]                       # не перевелось — в окне видно английский


def test_postprocess_and_updates():
    updates = []
    live = LiveTranslation(FakeTranslator(), lambda: updates.append(1), postprocess=str.upper)
    feed(live, ["One."])
    assert live.finish(5) == "[ONE.]"
    assert updates


def test_assign_segments_matches_sentences():
    segs = [("Вам следует начать. ", "You should start. "), ("Может быть, вам стоит. ", "Maybe you should. "),
            ("Вот.", "Here.")]
    assert assign_segments(segs, ["You should start.", "Maybe you should.", "Here."]) == \
        ["Вам следует начать.", "Может быть, вам стоит.", "Вот."]


def test_assign_segments_google_splits_or_merges():
    # Google разрезал наше первое предложение на два — оба куска ему; склеил бы — второе получит пусто
    segs = [("Мистер. ", "Mr. "), ("Смит пришёл. ", "Smith came. "), ("Всё.", "That's all.")]
    assert assign_segments(segs, ["Mr. Smith came.", "That's all."]) == ["Мистер. Смит пришёл.", "Всё."]
    segs = [("Один, два.", "One. Two.")]
    assert assign_segments(segs, ["One.", "Two."]) == ["Один, два.", ""]


def test_assign_segments_mismatch_falls_back():
    assert assign_segments([("Что-то другое.", "Something else entirely different.")], ["A.", "B."]) == \
        ["Что-то другое.", ""]
