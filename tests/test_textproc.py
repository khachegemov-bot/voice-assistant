"""Склейка распознанных кусков в текст, голосовые команды, слова из токенов модели."""
import pytest

from textproc import (append_piece, apply_commands, apply_replacements, is_filler, join_to_previous, mend_seam,
                      parse_replacements, split_sentences, tidy, tokens_to_words)


# ── стык кусков итоговой сверки ──

def seam(text, piece, heard):
    mended = mend_seam(text, piece, heard.split())
    return append_piece(*mended, "ru", keep_case=True) if mended else None


def test_seam_removes_false_period():
    # живая запись: пауза-раздумье посреди фразы пришлась на разрез записи
    assert seam("Пусть он опирается не на то, на каком языке расположена клавиатура.",
                "А именно на том, на каком языке я разговариваю.",
                "на каком языке расположена клавиатура, а именно на том") == \
        "Пусть он опирается не на то, на каком языке расположена клавиатура, а именно на том, " \
        "на каком языке я разговариваю."


def test_seam_keeps_real_sentence_end():
    assert seam("Купи хлеб.", "Потом позвони маме.", "Купи хлеб. Потом позвони") == "Купи хлеб. Потом позвони маме."


def test_seam_adds_missing_period():
    assert seam("Он сказал, что придёт только вечером", "Нужно проверить файлы.",
                "придёт только вечером. Нужно проверить") == \
        "Он сказал, что придёт только вечером. Нужно проверить файлы."


def test_seam_keeps_name_capitalized():
    assert seam("Скажи.", "Маше, что я опоздаю.", "Скажи Маше, что") == "Скажи Маше, что я опоздаю."


def test_seam_not_found_falls_back():
    assert mend_seam("Купи хлеб.", "Молоко.", "что-то совсем другое".split()) is None
    assert mend_seam("Список:\n", "Хлеб.", "Список: Хлеб.".split()) is None      # после «новой строки» не трогаем


# ── голосовые команды ──

def test_new_line_ru():
    assert apply_commands("Купи хлеб, новая строка молоко", "ru") == "Купи хлеб\nМолоко"


def test_new_paragraph_en():
    assert apply_commands("Hello. New paragraph. how are you", "en") == "Hello.\n\nHow are you"


def test_commands_ignore_other_language():
    assert apply_commands("Hello new line world", "ru") == "Hello new line world"


# ── склейка кусков ──

def test_continuation_starts_lowercase():
    assert join_to_previous("Который был вчера", "Удали файл,") == "который был вчера"


@pytest.mark.parametrize("piece", ["I think so", "NASA launched"])
def test_continuation_keeps_words_that_are_always_capitalized(piece):
    assert join_to_previous(piece, "Well,") == piece


def test_new_sentence_keeps_capital():
    assert join_to_previous("Как дела?", "Привет.") == "Как дела?"


def test_false_period_becomes_comma():
    """Модель поставила точку на паузе, а фраза продолжилась — точка лишняя."""
    assert append_piece("Удали файл.", "который только что создал.", "ru") == "Удали файл, который только что создал."


def test_real_sentence_end_is_kept():
    assert append_piece("Привет.", "Как дела?", "ru") == "Привет. Как дела?"


def test_ellipsis_is_kept():
    assert append_piece("Ну...", "и что дальше", "ru") == "Ну... и что дальше"


def test_continuation_after_comma_is_lowercased():
    assert append_piece("Купи хлеб,", "Молоко и сыр.", "ru") == "Купи хлеб, молоко и сыр."


def test_new_paragraph_has_no_dangling_space():
    assert append_piece("Первая фраза.", "Новый абзац. Вторая фраза.", "ru") == "Первая фраза.\n\nВторая фраза."


def test_piece_after_new_line_has_no_leading_space():
    assert append_piece("Список:\n", "Хлеб.", "ru") == "Список:\nХлеб."


def test_first_piece():
    assert append_piece("", "Привет.", "ru") == "Привет."


def test_lectures_do_not_apply_commands():
    assert append_piece("Hello.", "Next, new line please.", "en", commands=False) == "Hello. Next, new line please."


# ── прочее ──

@pytest.mark.parametrize("text", ["Ммм", "Угу.", "Hmm", "А-а-а", "uh, um"])
def test_fillers(text):
    assert is_filler(text)


@pytest.mark.parametrize("text", ["Ммм, привет", "Да", "", "OK"])
def test_not_fillers(text):
    assert not is_filler(text)


def test_split_sentences():
    assert split_sentences("Один. Два? Три! Четыре") == ["Один.", "Два?", "Три!", "Четыре"]


def test_tidy():
    assert tidy("almost8 months, вторник— встреча") == "almost 8 months, вторник — встреча"


def test_tokens_to_words():
    tokens = ["▁при", "вет", "▁как", "▁де", "ла"]
    assert tokens_to_words(tokens, [0.0, 0.1, 0.4, 0.7, 0.8]) == [("привет", 0.0), ("как", 0.4), ("дела", 0.7)]


def test_lone_space_token_starts_new_word():
    """Отдельный токен «только пробел» — раньше терялся, и слова слипались: «времядиктовки»."""
    tokens = ["▁во", "▁", "время", "▁", "дик", "товки"]
    words = [w for w, _ in tokens_to_words(tokens, [0, 0.1, 0.2, 0.5, 0.6, 0.7])]
    assert words == ["во", "время", "диктовки"]


def test_russian_ya_is_lowercase_mid_sentence():
    """Русское «я» посреди фразы — со строчной (раньше оставалось «…например, Я включаю»)."""
    assert join_to_previous("Я включаю приложение", "Вот, например,") == "я включаю приложение"


# ── запинки и оговорки ──

@pytest.mark.parametrize("raw,clean", [
    ("помогать мне отве- э-э-э отвечать на вопросы.", "помогать мне отвечать на вопросы."),
    ("Э-э, я думаю, что да.", "Я думаю, что да."),
    ("И всё, эм.", "И всё."),
    ("Ну, ммм, хорошо", "Ну, хорошо"),
    ("А я не знаю, а-а-а, может быть", "А я не знаю, может быть"),
    ("Uh, I think um we should go.", "I think we should go."),
    ("Это ко- компания", "Это компания"),
])
def test_disfluencies_removed(raw, clean):
    assert tidy(raw) == clean


@pytest.mark.parametrize("text", ["А вот и я.", "Мама мыла раму.", "Северо-запад", "Hmm is a word here? No."])
def test_real_words_kept(text):
    expected = text if not text.startswith("Hmm") else "Is a word here? No."
    assert tidy(text) == expected


# ── словарь замен ──

RULES = parse_replacements("клоуд* = Claude\nчерез cloud → через Claude\n лоуда -> Claude\nстрока без замены")


def test_parse_replacements():
    assert RULES == [("клоуд*", "Claude"), ("через cloud", "через Claude"), ("лоуда", "Claude")]


def test_apply_replacements():
    text = "Как чат клоуда, через Cloud, а Клоуду я напишу. Cloudflare не трогаем."
    assert apply_replacements(text, RULES) == "Как чат Claude, через Claude, а Claude я напишу. Cloudflare не трогаем."


def test_replacement_is_whole_word_only():
    assert apply_replacements("переклоудка", [("клоуд", "Claude")]) == "переклоудка"


# ── стоп-слово ──

from textproc import ends_with_stop_word, parse_stop_words, strip_stop_word  # noqa: E402

STOPS = parse_stop_words("отправь, Send")


def test_parse_stop_words():
    assert STOPS == ["отправь", "send"]


@pytest.mark.parametrize("text", ["Привет. Как дела? Отправь.", "Купи хлеб и молоко, отправь.", "Hello there. Send!",
                                  "Отправьте.", "Ну всё, отправ", "Отправь"])
def test_stop_word_at_the_end(text):
    assert ends_with_stop_word(text, STOPS)


@pytest.mark.parametrize("text", ["Отправь письмо Маше.", "Я отправлю завтра.", "Завтра я отправлю.", "Привет.", "",
                                  # слово упомянули, а не сказали командой (живые записи)
                                  "Потому что я сейчас говорю: «Отправь».", "Я должен сказать слово «отправь».",
                                  "Он написал: отправь."])
def test_no_stop_word(text):
    assert not ends_with_stop_word(text, STOPS)


@pytest.mark.parametrize("raw,clean", [
    ("Привет. Как дела? Отправь.", "Привет. Как дела?"),
    ("Купи хлеб и молоко, отправь.", "Купи хлеб и молоко."),
    ("Напиши Маше, что я опоздаю. Отправь!", "Напиши Маше, что я опоздаю."),
    ("Отправь.", ""),
    ("Отправь письмо Маше.", "Отправь письмо Маше."),
    ("Я говорю: «отправь».", "Я говорю: «отправь»."),
    ("То есть был очень естественен отправь", "То есть был очень естественен."),
])
def test_strip_stop_word(raw, clean):
    assert strip_stop_word(raw, STOPS) == clean


def test_stop_words_off():
    assert not ends_with_stop_word("Как дела? Отправь.", []) and strip_stop_word("Отправь.", []) == "Отправь."


# ── перевод лекций: единое обращение «вы» ──

from textproc import to_formal_you  # noqa: E402


@pytest.mark.parametrize("raw,formal", [
    # с ваших лекций: Google сам выбирал то «ты», то «вы»
    ("Вам следует начать. Может быть, тебе стоит начать притворяться.",
     "Вам следует начать. Может быть, вам стоит начать притворяться."),
    ("Ты знаешь? Если вам нужно симулировать улыбку, возможно, вам стоит просто притвориться.",
     "Вы знаете? Если вам нужно симулировать улыбку, возможно, вам стоит просто притвориться."),
    ("И тогда, возможно, ты понравишься людям. Возможно, у тебя будет лучшая жизнь.",
     "И тогда, возможно, вы понравитесь людям. Возможно, у вас будет лучшая жизнь."),
    ("И я бы хотел, чтобы ты был фальшивым.", "И я бы хотел, чтобы вы были фальшивым."),
    # местоимения в разных падежах
    ("Я думаю о тебе и говорю тебе спасибо.", "Я думаю о вас и говорю вам спасибо."),
    ("Это твоя книга, а это твоих друзей.", "Это ваша книга, а это ваших друзей."),
    ("Я пойду с тобой.", "Я пойду с вами."),
    # глаголы, прошедшее время и краткие формы после «ты»
    ("Ты уже сделала это?", "Вы уже сделали это?"),
    ("Ты остался дома, потому что ты сам так решил.", "Вы остались дома, потому что вы сами так решили."),
    ("Ты прав, ты должен попробовать.", "Вы правы, вы должны попробовать."),
    ("Ты смог, и ты хочешь ещё.", "Вы смогли, и вы хотите ещё."),
    ("Если создашь канал, то увидишь результат.", "Если создадите канал, то увидите результат."),
    # повелительные
    ("Посмотри внимательно и улыбнись.", "Посмотрите внимательно и улыбнитесь."),
    ("Давай не будем спешить, будь спокоен.", "Давайте не будем спешить, будьте спокоен."),
])
def test_formal_you(raw, formal):
    assert to_formal_you(raw) == formal


@pytest.mark.parametrize("text", [
    "Вам следует начать, а вы все должны стать честнее.",        # уже «вы» — без изменений
    "Он лишь сказал, что тишь да гладь.",                        # «лишь», «тишь» — не глаголы
    "Мы все знаем, что он был прав.",                            # «был прав» не после «ты» — не трогаем
    "Скучный. Это дерьмо.",
])
def test_formal_you_leaves_other_text(text):
    assert to_formal_you(text) == text
