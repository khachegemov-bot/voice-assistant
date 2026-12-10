"""Обработка распознанного текста: голосовые команды, склейка кусков в одну фразу, слова из токенов
модели. Чистые функции без зависимостей — их легко проверять тестами (tests/test_textproc.py)."""
import re


COMMANDS = {   # голосовые команды
    "ru": [(r",?\s*\bновый абзац\b[,.!]?\s*", "\n\n"), (r",?\s*\b(?:новая строка|с новой строки)\b[,.!]?\s*", "\n")],
    "en": [(r",?\s*\bnew paragraph\b[,.!]?\s*", "\n\n"), (r",?\s*\bnew line\b[,.!]?\s*", "\n")],
}


def apply_commands(text: str, lang: str) -> str:
    for rx, repl in COMMANDS[lang]:
        text = re.sub(rx, repl, text, flags=re.I)
    return re.sub(r"\n(\s*)(\w)", lambda m: "\n" + m.group(1) + m.group(2).upper(), text)


def join_to_previous(text: str, prev: str) -> str:
    """Кусок продолжает незаконченную фразу — не начинаем его с заглавной буквы."""
    if not prev or not text or prev.endswith("\n") or prev.rstrip()[-1:] in ".!?…":
        return text
    first = text.split(" ", 1)[0].strip(",.!?")
    # английское «I» пишется с заглавной всегда, а русское «я» посреди фразы — со строчной
    if first in ("I", "I'm", "I've", "I'll", "I'd") or (len(first) > 1 and first.isupper()):
        return text
    last = re.findall(r"[^\W\d_]", prev)[-1:]
    if last and first[:1].isalpha() and last[0].isascii() != first[0].isascii():
        return text                                   # сменился язык («…ну хотя. Hello…») — новая фраза
    return text[0].lower() + text[1:]


def _seam_word(word: str) -> str:
    return re.sub(r"[^\w-]", "", word.lower().replace("ё", "е"))


def mend_seam(text: str, piece: str, heard: list[str]) -> tuple[str, str] | None:
    """Стык двух кусков итоговой сверки. Каждый кусок модель распознаёт отдельно и на его краях ставит точку
    и заглавную букву — даже посреди фразы («…расположена клавиатура. А именно на том…»). heard — слова
    того же места, распознанные одним куском через стык: какой знак модель ставит, слыша обе стороны, такой
    и оставляем. Возвращает исправленные (text, piece) или None, если стык в heard не нашёлся."""
    m = re.match(r"(.*\s)?(\S+)\s*$", text, re.S)
    first = piece.split(" ", 1)
    if not m or not first[0] or text.endswith("\n"):
        return None
    head, last = m.group(1) or "", m.group(2)
    a, b = _seam_word(last), _seam_word(first[0])
    for i in range(len(heard) - 1):
        if a and b and _seam_word(heard[i]) == a and _seam_word(heard[i + 1]) == b:
            break
    else:
        return None
    mark = re.search(r"[^\w]*$", heard[i]).group()          # знак после слова — как в heard
    last = re.sub(r"[^\w]*$", "", last) + mark
    nxt = re.match(r"\W*", first[0]).end()                  # буква — после кавычки, если она есть
    word = first[0]
    if nxt < len(word):
        cap = heard[i + 1][re.match(r"\W*", heard[i + 1]).end():][:1]
        word = word[:nxt] + (word[nxt].upper() if cap.isupper() else word[nxt].lower()) + word[nxt + 1:]
    return head + last, " ".join([word] + first[1:])


def append_piece(text: str, piece: str, lang: str = "", commands: bool = True, keep_case: bool = False) -> str:
    """Дописать засчитанный кусок к тексту. Если модель поставила точку на паузе, а следующий кусок
    продолжает фразу со строчной буквы («удали файл. который…») — точка лишняя, меняем её на запятую.
    keep_case — заглавная буква куска уже выверена (mend_seam), не трогаем её."""
    if not keep_case:
        piece = join_to_previous(piece, text)
    tail = text.rstrip()
    if tail.endswith(".") and not tail.endswith("..") and piece[:1].islower():
        text = tail[:-1] + ","
    if commands and lang:
        piece = apply_commands(piece, lang)
    if piece.startswith("\n"):                        # «новый абзац» в начале куска — без пробела в конце строки
        return text.rstrip(" ") + piece
    sep = "" if not text or text.endswith("\n") else " "
    return text + sep + piece


def is_filler(text: str) -> bool:
    """«А-а-а», «Ммм», «Угу», «Uh», «Hmm» без настоящих слов — не печатаем."""
    words = re.findall(r"\w+", text.lower())
    fillers = ("угу", "ага", "хм", "эм", "uh", "um", "hmm", "mm", "mhm", "uhm")
    return bool(words) and all(len(set(w)) == 1 or w in fillers for w in words)


def split_sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]


def tidy(text: str) -> str:
    """Мелкие правки распознанного куска: «almost8» → «almost 8», «вторник— встреча» → «вторник — встреча»,
    без запинок («э-э-э», «эм», «uh») и оборванных начал слов («отве- отвечать»)."""
    text = re.sub(r"([A-Za-z])(\d)", r"\1 \2", text)
    return drop_disfluencies(re.sub(r"(\w)—", r"\1 —", text))


# запинки: «э», «э-э-э», «эм», «ммм», «м-м», «хм», «а-а-а» (просто «а» — настоящее слово), «uh», «um», «erm»
_FILLER = re.compile(r"^(?:э+(?:-э+)*|эм+|м{2,}|м+(?:-м+)+|хм+|а+(?:-а+)+|u+h+|u+m+|uhm|erm?|hmm+|m{2,})$", re.I)
_EDGE = ",.…!?;:«»\"()"


def drop_disfluencies(text: str) -> str:
    """Убрать запинки и оговорки, сохранив знаки препинания: «помогать мне отве- э-э-э отвечать» →
    «помогать мне отвечать», «Э-э, я думаю» → «Я думаю», «и всё, эм.» → «и всё.»."""
    words = [w for w in text.split(" ") if w]
    kept: list[str] = []
    cap_next = False
    for w in words:
        core = w.strip(_EDGE)
        if core and _FILLER.match(core):
            end = w[len(w.rstrip(".!?…")):]            # запинка закончила фразу — точку отдаём предыдущему
            if end and kept and not kept[-1].endswith((".", "!", "?", "…")):
                kept[-1] = kept[-1].rstrip(",;:") + end
            if (not kept or kept[-1].endswith((".", "!", "?", "…"))) and core[:1].isupper():
                cap_next = True                       # запинка стояла в начале фразы
            continue
        if cap_next and w[:1].islower():
            w = w[0].upper() + w[1:]
        cap_next = False
        kept.append(w)
    out: list[str] = []                               # оборванное слово: «отве-», а следом «отвечать»
    for i, w in enumerate(kept):
        if len(w) > 2 and w.endswith("-") and i + 1 < len(kept) and \
                kept[i + 1].strip(_EDGE).lower().startswith(w[:-1].strip(_EDGE).lower()):
            continue
        out.append(w)
    return " ".join(out)


def parse_replacements(text: str) -> list[tuple[str, str]]:
    """Словарь замен из настроек: по строке «как слышится = как писать» (можно «→» или «->»).
    Звёздочка в конце — любое окончание: «клоуд* = Claude» заменит «клоуд», «клоуда», «клоуду»."""
    rules = []
    for line in text.splitlines():
        parts = re.split(r"\s*(?:=|→|->)\s*", line.strip(), maxsplit=1)
        if len(parts) == 2 and parts[0] and parts[1]:
            rules.append((parts[0], parts[1]))
    return rules


def apply_replacements(text: str, rules: list[tuple[str, str]]) -> str:
    """Заменить слова по словарю: целиком, без учёта регистра; несколько слов — через любые пробелы."""
    for src, dst in rules:
        star = src.endswith("*")
        words = src.rstrip("*").split()
        if not words:
            continue
        rx = r"(?<!\w)" + r"\s+".join(map(re.escape, words)) + (r"\w*" if star else "") + r"(?!\w)"
        text = re.sub(rx, lambda m, dst=dst: dst, text, flags=re.I)
    return text


def tokens_to_words(tokens: list[str], times: list[float]) -> list[tuple[str, float]]:
    """Склеивает кусочки слов от модели в слова. Пробел в начале кусочка — начало нового слова.
    Важно: у моделей есть и отдельный кусочек «просто пробел» — после него тоже начинается новое
    слово (раньше он терялся, и слова слипались: «во времядиктовки», «могувернуть»)."""
    words: list[list] = []
    new_word = True
    for tok, t in zip(tokens, times, strict=False):
        if tok.startswith(" ") or tok.startswith("▁"):
            new_word = True
            tok = tok.lstrip(" ▁")
        if not tok:
            continue                                  # кусочек «только пробел» — следующий начнёт слово
        if new_word or not words:
            words.append([tok, float(t)])
            new_word = False
        else:
            words[-1][0] += tok
    return [(w, t) for w, t in words]


# ── стоп-слово: «…и вот это всё. Отправь.» — диктовка заканчивается сама ──

def _norm_stop(word: str) -> str:
    return re.sub(r"[^\w]", "", word.lower().replace("ё", "е"))


def parse_stop_words(text: str) -> list[str]:
    """«отправь, send» → ["отправь", "send"]."""
    return [w for w in (_norm_stop(x) for x in re.split(r"[,;\n]+", text or "")) if w]


def _is_stop(word: str, stops: list[str]) -> bool:
    w = _norm_stop(word)
    # «отправь», вежливое «отправьте» и «отправ» (модель иногда теряет мягкий знак) — но не «отправлю»
    return bool(w) and any(w in (s, s + "те", s[:-1] if s.endswith("ь") else s) for s in stops)


def _stop_at_end(words: list[str], stops: list[str]) -> bool:
    """Последнее слово — стоп-слово, сказанное командой. Упомянутое слово модель берёт в кавычки
    («я сейчас говорю: «отправь»…», «должен сказать слово «отправь»») — на живых записях из-за этого
    диктовка обрывалась посреди фразы, если после слова была пауза-раздумье."""
    if not (stops and words and _is_stop(words[-1], stops)):
        return False
    if re.search(r"[«»\"“”„]", words[-1]):
        return False                                  # в кавычках — слово упомянули
    return not (len(words) > 1 and words[-2].endswith(":"))     # «говорю: отправь» — пересказ


def ends_with_stop_word(text: str, stops: list[str]) -> bool:
    """Последнее слово текста — стоп-слово («…как дела? Отправь.»)."""
    return _stop_at_end(text.split(), stops)


def strip_stop_word(text: str, stops: list[str]) -> str:
    """Убрать стоп-слово в конце: «Купи хлеб, отправь.» → «Купи хлеб.», «Как дела? Отправь.» → «Как дела?»."""
    words = text.rstrip().split(" ")
    if not _stop_at_end(words, stops):
        return text
    rest = " ".join(words[:-1]).rstrip()
    if rest.endswith((",", ";", ":", "—", "-")):
        rest = rest.rstrip(",;:—- ") + "."
    elif rest[-1:].isalnum():                         # «…очень естественен отправь» — стоп-слово закончило фразу
        rest += "."
    return rest


# ── перевод лекций: единое обращение «вы» ──
# Google переводит каждое предложение отдельно и сам решает, «ты» или «вы», — в одной речи обращение скачет
# («Вам следует начать. Может быть, тебе стоит…»), даже внутри одного запроса. Приводим всё к «вы»: оно верно
# и для одного слушателя, и для зала (обратная замена ломала бы множественное число — «all of you»).

_YOU = {"ты": "вы", "тебя": "вас", "тобой": "вами", "тобою": "вами", "твой": "ваш", "твоя": "ваша",
        "твоё": "ваше", "твое": "ваше", "твои": "ваши", "твоего": "вашего", "твоей": "вашей", "твоему": "вашему",
        "твоим": "вашим", "твоих": "ваших", "твоими": "вашими", "твою": "вашу", "твоём": "вашем", "твоем": "вашем"}
_LOC = {"о", "об", "обо", "в", "во", "на", "при"}            # «о тебе» → «о вас», а просто «тебе» → «вам»
# частые повелительные формы: «посмотри» → «посмотрите», «улыбнись» → «улыбнитесь» (без словаря морфологии
# повелительное от существительного не отличить — поэтому только известные слова)
_IMPERATIVE = set("""давай слушай послушай смотри посмотри взгляни подумай представь запомни помни попробуй
    сделай делай скажи расскажи покажи знай будь перестань прекрати вставай иди пойди возьми бери дай начни
    продолжай забудь забывай оставь держи верь поверь подожди жди обрати позволь вернись
    остановись улыбнись открой закрой читай прочитай пиши напиши найди используй учись занимайся думай живи
    люби береги спроси ответь выбери проверь нажми включи выключи пойми понимай убедись попытайся старайся
    постарайся двигайся работай отдохни расслабься успокойся наслаждайся вспомни заметь сравни посчитай
    добавь измени создай подпишись поставь оцени пиши звони позвони приходи приезжай""".split())
_SHORT = {"прав": "правы", "права": "правы", "готов": "готовы", "готова": "готовы", "должен": "должны",
          "должна": "должны", "уверен": "уверены", "уверена": "уверены", "рад": "рады", "рада": "рады",
          "согласен": "согласны", "согласна": "согласны", "свободен": "свободны", "свободна": "свободны",
          "нужен": "нужны", "нужна": "нужны", "способен": "способны", "способна": "способны", "сам": "сами",
          "сама": "сами", "один": "одни", "одна": "одни"}
_PAST_IRREGULAR = {"мог": "могли", "могла": "могли", "смог": "смогли", "смогла": "смогли", "помог": "помогли",
                   "помогла": "помогли", "шёл": "шли", "шел": "шли", "шла": "шли", "пришёл": "пришли",
                   "пришел": "пришли", "пришла": "пришли", "ушёл": "ушли", "ушел": "ушли", "ушла": "ушли",
                   "нашёл": "нашли", "нашел": "нашли", "нашла": "нашли", "пошёл": "пошли", "пошел": "пошли",
                   "пошла": "пошли", "вышел": "вышли", "вышла": "вышли", "зашёл": "зашли", "зашла": "зашли",
                   "прошёл": "прошли", "прошел": "прошли", "прошла": "прошли", "привык": "привыкли",
                   "привыкла": "привыкли", "вырос": "выросли", "выросла": "выросли", "достиг": "достигли",
                   "достигла": "достигли", "лёг": "легли", "легла": "легли", "умер": "умерли", "умерла": "умерли"}
_NOT_VERB = {"лишь", "тишь", "брешь", "плешь"}               # на «-ешь/-ишь», но не глаголы
_NOT_PAST = {"мол", "пол", "стол", "зал", "гол", "кол", "вол", "футбол", "сигнал", "дела", "тела", "сила", "мила",
             "школа", "села", "скала", "пчела", "стрела", "игла"}   # на «-л/-ла», но не глаголы
_VERB_IRREGULAR = {"хочешь": "хотите", "ешь": "едите", "съешь": "съедите"}
_SUBJECTS = {"я", "он", "она", "оно", "мы", "они", "вы", "кто"}  # другое подлежащее — дальше глаголы уже не «ты»
_PREPS = {"в", "во", "на", "из", "к", "ко", "с", "со", "по", "для", "о", "об", "обо", "у", "от", "до", "за", "под",
          "над", "при", "через", "без", "про", "из-за"}       # после предлога — существительное, не глагол
_CLAUSE_END = re.compile(r"[,.!?;:—()«»\"]")
_AFTER_TY = 6            # столько слов после «ты» (в той же части предложения) смотрим на прошедшее время


def _like(src: str, dst: str) -> str:
    return dst[:1].upper() + dst[1:] if src[:1].isupper() else dst


def _verb_2sg(low: str) -> str | None:
    """«знаешь» → «знаете», «понравишься» → «понравитесь», «создашь» → «создадите»; не глагол — None."""
    if low in _NOT_VERB:
        return None
    if low in _VERB_IRREGULAR:
        return _VERB_IRREGULAR[low]
    if low.endswith("дашь"):                                  # дашь, создашь, продашь, отдашь…
        return low[:-4] + "дадите"
    for a, b in (("ешься", "етесь"), ("ёшься", "ётесь"), ("ишься", "итесь"), ("ешь", "ете"), ("ёшь", "ёте"),
                 ("ишь", "ите")):
        if low.endswith(a) and len(low) > len(a) + 1:
            return low[:-len(a)] + b
    return None


def _past_plural(low: str) -> str | None:
    """«был» → «были», «сделала» → «сделали», «остался» → «остались»; не глагол прошедшего времени — None."""
    if low in _PAST_IRREGULAR:
        return _PAST_IRREGULAR[low]
    if low in _NOT_PAST:
        return None
    m = re.fullmatch(r"(.+?[аяеёиыоуэю])(л|ла)(ся|сь)?", low)
    if not m or len(m.group(1)) < 2:
        return None
    return m.group(1) + "ли" + ("сь" if m.group(3) else "")


def to_formal_you(text: str) -> str:
    """Обращение «ты» → «вы» во всём тексте: местоимения, глаголы («ты знаешь» → «вы знаете»), прошедшее время
    и краткие формы после «ты» («ты сам так решил» → «вы сами так решили»), частые повелительные («посмотри» →
    «посмотрите»). Полные прилагательные не трогаем: «вы были фальшивым» верно при вежливом «вы» одному человеку."""
    out, last, prev = [], 0, ""
    after_ty = 0                                  # сколько слов ещё может относиться к «ты» (до запятой и т. п.)
    for m in re.finditer(r"[А-Яа-яЁё]+(?:-[А-Яа-яЁё]+)*", text):
        w = m.group(0)
        low = w.lower()
        if after_ty and _CLAUSE_END.search(text[last:m.start()]):
            after_ty = 0
        new = None
        if low == "ты":
            new, after_ty = "вы", _AFTER_TY + 1
        elif low == "тебе":
            new = "вас" if prev in _LOC else "вам"
        elif low in _YOU:
            new = _YOU[low]
        elif after_ty and low in _SUBJECTS:
            after_ty = 0
        elif after_ty and low in _SHORT:
            new = _SHORT[low]
        elif after_ty and prev not in _PREPS and _past_plural(low):
            new = _past_plural(low)
        elif low in _IMPERATIVE:
            new = low[:-2] + "тесь" if low.endswith("сь") else low + "те"
        else:
            new = _verb_2sg(low)
        if new is not None:
            out.append(text[last:m.start()] + _like(w, new))
        else:
            out.append(text[last:m.end()])
        last = m.end()
        prev = low
        after_ty = max(0, after_ty - 1)
    out.append(text[last:])
    return "".join(out)
