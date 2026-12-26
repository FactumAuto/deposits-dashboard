#!/usr/bin/env python3
"""
Синхронизация «Депозиты в работе» из Bitrix24.

Забирает из Bitrix24 депозиты (сделки в рабочих стадиях), звонки Ringostat,
комментарии, подборы (ссылки на авто в комментариях), задачи «Торги» и
«Просчёт ремонта», офисы и менеджеров. Собирает файл для сайта:

  site/data.enc.json  — зашифрованный паролем (если задан DASH_PASSWORD)
  site/data.json      — открытый (только если пароль НЕ задан, для локальной проверки)

Переменные окружения:
  BITRIX_WEBHOOK   https://factum-group.bitrix24.eu/rest/<user_id>/<token>/
  DASH_PASSWORD    пароль для сайта (рекомендуется)
  SITE_URL         адрес сайта (необязательно; в GitHub Actions берётся из имени репозитория).
                   Нужен, чтобы забрать прошлые снимки для сравнения «к вчера».
"""
import base64
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------- настройки
CATEGORY_ID = 0  # воронка «Default pipeline»
STAGES = [  # рабочие стадии депозитов, по порядку
    ("4", "Депозит. Торгуем то, что хочет клиент"),
    ("UC_23XX7W", "Депозит на возврате"),
    ("5", "Активно двигаем по параметрам"),
    ("6", "Близок к реализации"),
]
WIN_STAGE = "7"      # «Выиграли — ждём оплату»: попадание сюда считаем выигрышем
WIN_DAYS = 30        # за сколько дней брать выигранные сделки для аналитики
DAILY_DAYS = 90      # за сколько дней пересчитывать статистику «по дням» (восстановление задним числом)
DAILY_KEEP_DAYS = 400  # сколько дней хранить статистику «по дням»
NOCRM_FROM = "2026-11-18"  # вкладка «Задачи без CRM»: задачи, поставленные начиная с этого дня (Киев)
TASKLIST_DAYS = 45  # список торгов/просчётов (со ссылками) для «Аналитика → По дням»
TEAM_ROOT_DEPARTMENTS = {"75", "40", "89"}  # «Отдел продаж», «Отдел покупок», «B2B» — все их менеджеры в списках
TORG_GROUP_ID = 12   # проект «1.2 Торги»
CALC_GROUP_ID = 10   # проект «1.1 Расчет ремонта США/Канада»
PICKUP_GROUP_ID = 14  # «1.3 Pick Up» — машину уже купили: такой депозит не идёт в «Передачу на ОР»
REALIZATION_DEPARTMENTS = {"85", "87"}  # «Реализация Олейников», «Релизация Величенко»: их депозиты уже на ОР
CHECK_GROUP_IDS = (8, 53, 6)  # «1.01 Китай - Запросы», «1.02 Корея - Запросы», «1.0 Европа - Запросы» — проверки/осмотры
OR_RED_DAYS = 30     # «Передача на ОР»: красный — больше 30 дней в депозите …
OR_YELLOW_FROM = 8   # … жёлтый — с 8-го дня в депозите …
OR_IDLE_DAYS = 7     # … если 7+ дней не было торгов и проверок
TASKS_LOOKBACK_DAYS = 120  # сколько дней задач в проектах просматривать
BIDS_DAYS = 45             # вкладка «Ставки»: торги за столько дней (наша ставка vs финальная на bid.cars)
FINALS_FILE = "data/finals.json"  # финальные ставки с bid.cars (собираются раз в день через браузер, см. README)
TALK_MIN_SEC = 30          # звонок короче — «недозвон», не разговор
HIST_HOURLY_KEEP_H = 26    # почасовые снимки для сравнения «к вчера»
HIST_DAILY_KEEP_D = 14     # по одному снимку в день — для истории

# комментарии, которые пишет бот / очередь лидов — не считаем работой менеджера
SYSTEM_COMMENT = re.compile(r"manychat\.com|Выдан через очередь|Рука поднята", re.I)
# ссылка на авто в комментарии = подбор
CAR_LINK = re.compile(
    r"(copart\.com|iaai\.com|manheim\.com|encar\.com|che168\.com|bid\.cars|olx\.|999\.md|"
    r"plc\.ua|mobile\.de|otomoto|autoscout|auto\.ria)", re.I)
# направление сделки: торги и просчёты ремонта считаем только для США/Канады
REGION_LINKS = {
    "usa": re.compile(r"copart\.com|iaai\.com|manheim\.com|bid\.cars|autoastat|stat\.vin|bidfax", re.I),
    "kor": re.compile(r"encar\.com|kbchachacha|kcar\.com", re.I),
    "chn": re.compile(r"che168\.com|dongchedi|autohome\.com", re.I),
    "eur": re.compile(r"mobile\.de|otomoto|autoscout|olx\.pl|autobazar|willhaben|leboncoin|marktplaats", re.I),
}
REGION_WORDS = {  # слова в названии сделки или в значении поля «Направление»
    "usa": re.compile(r"сша|\busa\b|америк|канад|\bcanada\b", re.I),
    "kor": re.compile(r"коре|korea", re.I),
    "chn": re.compile(r"кита|\bchina\b|\bbyd\b", re.I),
    "eur": re.compile(r"европ|europe|\beu\b|германи", re.I),
}
REGION_RECENT_DAYS = 30
_NB = r"(?<![а-яёіїєґa-z])"  # начало слова (в т.ч. кириллица): «скорее» не считается «Кореей»
REGION_KW = {  # как менеджеры пишут направление в комментариях
    "usa": re.compile(_NB + r"(сша|америк[а-яёіїє]*|канад[а-яёіїє]*|usa)(?![a-z])", re.I),
    "kor": re.compile(_NB + r"(коре[яиюйеі][а-яёіїє]*|корейск[а-яёіїє]*|korea[a-z]*)", re.I),
    "chn": re.compile(_NB + r"(кита[йяюеї][а-яёіїє]*|китайск[а-яёіїє]*|china|byd|zeekr|geely|chery|haval|changan|voyah|xpeng|lixiang|li ?auto|leapmotor|denza|юань)(?![a-z])", re.I),
    "eur": re.compile(_NB + r"(европ[а-яёіїє]*|європ[а-яёіїє]*|германи[а-яёіїє]*|німеччин[а-яёіїє]*|eu)(?![a-z])", re.I),
}
REGION_NEG = re.compile(r"(не|ні|без)\s+(хоч|хоче|смотр|дивит|рассматр|розгляд|интерес|цікав|подход|підход|нужн|треба|надо)", re.I)
BBCODE = re.compile(r"\[/?[^\]]+\]")
URL = re.compile(r"https?://\S+")
VIN = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")
LOT_IN_LINK = re.compile(r"(?:copart\.com/lot/|VehicleDetail/)(\d{6,9})", re.I)
LOT_8 = re.compile(r"(?:lot/|VehicleDetail/|\b)(\d{8})\b")
PHONE = re.compile(r"\d[\d\s\-()]{8,}\d")

# ---- ставка в задаче торгов: «Макс ставка 20 900 + 200$», «Ставка=8700!!», «ставка 3300 уже с добивкой» …
_NUM = r"(\d{1,3}(?:[ \u00a0]\d{3})+(?![\d])|\d{1,3}(?:,\d{3})+(?![\d])|\d{3,6}(?![\d]))"
_CUR = r"(?:\s*(?:\$|usd|cad|кад\w*|дол\w*|канадск\w*(?:\s+доллар\w*)?))?"
BID_KW = re.compile(r"(?:макс\w*\.?\s*)?(?:[сc]тавк\w*|макс\w*)\s*[=:\-–]?\s*\$?\s*" + _NUM, re.I)
BID_BEFORE_KW = re.compile(_NUM + _CUR + r"\s*макс\w*(?:\s*[сc]тавк\w*)?", re.I)
BID_BANG = re.compile(_NUM + r"\s*\$?\s*!{2,}")
BID_AFTER_VIN = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b[\s\-–/]+" + _NUM + r"(?=\s*(?:\$|\(|$))", re.I)
BID_INCL = re.compile(r"^.{0,25}?(?:уже|это|вже)\s+(?:с|з)\s+добив", re.I)
BID_NO_ADD = re.compile(r"^.{0,25}?без\s+добив", re.I)
BID_ADD = re.compile(r"^" + _CUR + r"\s*[-–,/]?\s*(?:\+\s*(?:добив\w*|добавк\w*)?|добив\w*|добавк\w*)\s*[=:]?\s*\$?\s*(\d{2,4})(?![\d])", re.I)
CAD_WORD = re.compile(r"кад|\bcad\b|канад", re.I)

# ---- критерии клиента (вкладка «Критерии»): из комментариев сделки
CRIT_KW = re.compile(
    r"критери|бюджет|марк[аи]\s*/\s*модел|пробі?ег|пробіг|комплектаці|комплектац|\bрок[иі]\s*:|\bгод[аы]?\s*:|колір|цвет|двигун|двигател|"
    r"паливо|топливо|салон|опці|опци|розгляда|рассматрива|хоче\b|хочет|интересу|цікав|под ключ|під ключ|привод|кузов|"
    r"гибрид|гібрид|електро|электро|дизель|бензин|альтернатив", re.I)
CRIT_STRONG = re.compile(r"критери|бюджет\s*[:—–-]|марк[аи]\s*/\s*модел|что хочет|що хоче|запрос\s*:|авто\s*:", re.I)
CRIT_LABELS = re.compile(
    r"(?:марка|модель|год[а-яё]*|рік|роки|пробег|пробіг|цвет[а-яё]*|колір|кольор[а-яіє]*|салон|комплектац[а-яіє]*|"
    r"опци[а-яё]*|опці[а-яіїє]*|двигат[а-яё]*|двигун|паливо|топливо|привод|бюджет|запрос)\s*[:–-]", re.I)
CRIT_NEG = re.compile(
    r"ушла за|ушел за|ушёл за|пішла за|просч[её]т был|прорахунок був|отправил[а]?\s.{0,30}вариант|скинув\s.{0,30}варіант|"
    r"надіслав\s.{0,30}варіант|торги на|на торги|выиграли|виграли|проиграли|програли|перебили|договор|договір|оплат|страхов|"
    r"предложить было нечего|нет вариантов|немає варіантів|созвонил|созвонились|передзвонив|поспілкувався|перезвон", re.I)
CRIT_SKIP = re.compile(r"Выдан через очередь|Рука поднята|^\s*(нбт|ндз|вніс|внес)\b", re.I)
BUDGET_TXT = re.compile(r"бюджет\w*\s*(?:клієнта|клиента)?\s*(?:[:—–-]|\s—\s)?\s*([^\n;]{1,70})", re.I)
_CURW = r"(?:\$|usd|дол\w*|у\.?\s?е\.?|евро|євро|euro|eur|€|злот\w*|зл\b|pln|грн)"
MONEY = re.compile(
    r"(?:\$\s?\d[\d\s.,]*\d\s*(?:к|k|тис\w*\.?|тыс\w*\.?)?|\d+(?:[.,]\d+)?\s*(?:-|–|до)?\s*\d*(?:[.,]\d+)?\s*(?:к|k|тис\w*\.?|тыс\w*\.?)\s*" + _CURW + "?"
    r"|\d[\d\s.,]*\d\s*" + _CURW + ")", re.I)
BUDGET_HEAD = re.compile(
    r"^(.{0,30}?\d[\d \u00a0.,]*(?:\s*[-–]\s*\d[\d \u00a0.,]*)?\s*(?:к\b|k\b|тис\w*\.?|тыс\w*\.?|т\b)?\s*" + _CURW + "?"
    r"(?:\s*\+\s*\d+\s*\$?)?(?:\s*(?:под|під)\s+ключ)?)", re.I)
CRIT_UPDATE = re.compile(r"бюджет|критери|подня|підня|підвищ|повыс|увелич|расшир|розшир|готов[а-яіїє]*\s+(?:смотреть|рассмотреть|розглянути|дивитис)|альтернатив", re.I)
BUDGET_CHANGE = re.compile(r"бюджет|подня|підня|підвищ|повыс|увелич|знизи|снизи|подняли|до\s+\d+\s*(?:к|k)\b", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
PHONE_ANY = re.compile(r"\+?\(?\d[\d\s\-().]{6,}\d")


def is_phone(s):
    """Похоже на телефон (а не на годы «2019-2022», пробег, цены): 10+ цифр или 9 цифр без года внутри."""
    if re.fullmatch(r"\(?(?:(?:19|20)\d\d[\s\-–./()]*)+", s.strip()):
        return False
    d = re.sub(r"\D", "", s)
    return len(d) >= 10 or (len(d) == 9 and not re.search(r"(?<!\d)(?:19|20)\d\d(?!\d)", s))


def comment_text(raw, limit=900):
    """Текст комментария для сайта: без BB-кодов, телефонов и почты; ссылки — только домен."""
    t = re.sub(r"\[/?(?:p|br|\*|list)[^\]]*\]", "\n", raw or "", flags=re.I)
    t = re.sub(r"\[url=([^\]]+)\][^\[]*\[/url\]", r" \1 ", t, flags=re.I)
    t = BBCODE.sub("", t)
    t = URL.sub(lambda m: "🔗" + re.sub(r"^https?://(www\.)?", "", m.group(0)).split("/")[0], t)
    t = EMAIL.sub("[почта]", t)
    t = PHONE_ANY.sub(lambda m: "[тел]" if is_phone(m.group(0)) else m.group(0), t)
    t = re.sub(r"[ \t\u00a0]+", " ", t)
    t = re.sub(r"\s*\n\s*", "\n", t).strip()
    t = re.sub(r"\n{2,}", "\n", t)
    return t if len(t) <= limit else t[:limit].rsplit(" ", 1)[0] + "…"


def crit_score(text):
    if not text or CRIT_SKIP.search(text):
        return 0
    kws = {m.group(0).lower()[:5] for m in CRIT_KW.finditer(text)}
    return len(kws) + (3 if CRIT_STRONG.search(text) else 0) + (1 if MONEY.search(text) else 0)


MILEAGE_AFTER = re.compile(r"^\s*(?:миль|милі|mi\b|miles|км|km|кілометр\w*|километр\w*|тыс\.?\s*км|тис\.?\s*км|т\.?\s*км|пробег|пробіг)", re.I)
MILEAGE_BEFORE = re.compile(r"(?:пробег|пробіг|пробега|пробігу)\W{0,3}(?:\w+\W+){0,2}$", re.I)
HAS_CUR = re.compile(r"\$|usd|дол|у\.?\s?е|евро|євро|eur|€|ключ|злот|зл\b|pln", re.I)
NEXT_LABEL = re.compile(r"\s(?:[А-ЯЁІЇЄA-Z][а-яёіїєa-z]+(?:\s[а-яёіїєa-z/]+)?\s*:|\d+\.\s)")


def money_value(s):
    """Сумма из строки бюджета в единицах валюты («25к» → 25000, «13 под ключ» → 13000); None, если нет."""
    m = re.search(r"(\d+(?:[ \u00a0]\d{3})*(?:[.,]\d+)?)\s*(к|k|т\b|тис|тыс)?", s or "", re.I)
    if not m:
        return None
    v = float(m.group(1).replace(" ", "").replace("\u00a0", "").replace(",", "."))
    if m.group(2) or v < 200:
        v *= 1000
    return v


def budget_of(text, strict=False):
    """Бюджет клиента: «Бюджет: …» (первое правдоподобное), иначе сумма с валютой / «к» (не пробег)."""
    text = text or ""
    for m in BUDGET_TXT.finditer(text):
        b = NEXT_LABEL.split(" " + m.group(1))[0]
        b = re.split(r"(?<=\D)\.\s|,\s*(?=[^\d\s])|\s*\(|✅", b)[0].strip(" .,:;—–-?!")
        h = BUDGET_HEAD.match(b)
        b = h.group(1).strip(" .,:;—–-") if h else b
        v = money_value(b)
        if v and 2000 <= v <= 500000:
            return b[:60]
    if strict:
        return None
    best = None
    for m in MONEY.finditer(text):
        tail = text[m.end():m.end() + 14]
        if not HAS_CUR.search(m.group(0)) and (MILEAGE_AFTER.search(tail) or MILEAGE_BEFORE.search(text[max(0, m.start() - 30):m.start()])):
            continue
        v = (m.group(0).strip() + (" под ключ" if re.match(r"\s*под\s+ключ|\s*під\s+ключ", tail, re.I) else ""))[:40]
        val = money_value(v)
        if not val or not 2000 <= val <= 500000:
            continue
        if HAS_CUR.search(v):
            return v
        best = best or v
    return best


def client_criteria(comments, deal_comment, car_field, year_field):
    """Критерии клиента: самый свежий «содержательный» комментарий (критерии, бюджет, марка/модель…)
    + более поздние комментарии, где менялся бюджет/критерии. Если таких нет — описание сделки."""
    items = []
    for c in comments:
        txt = comment_text(c.get("COMMENT"))
        if len(txt) < 25 or SYSTEM_COMMENT.search(c.get("COMMENT") or ""):
            continue
        items.append((ms(c.get("CREATED")) or 0, str(c.get("AUTHOR_ID") or ""), txt))
    items.sort(key=lambda x: -x[0])
    def kind(t):  # 2 — структурированные критерии, 1 — похоже на критерии, 0 — нет
        sc, lab, neg = crit_score(t), len(CRIT_LABELS.findall(t)), len(CRIT_NEG.findall(t))
        if sc >= 4 and (lab >= 2 or re.search(r"критери", t, re.I)) and neg <= lab:
            return 2
        return 1 if sc >= 5 and not neg else 0
    main = next((x for x in items if kind(x[2]) == 2), None) or next((x for x in items if kind(x[2]) == 1), None)
    out = {"car": " ".join(v for v in (clean_title(car_field or ""), clean_title(year_field or "")) if v) or None}
    if main:
        out.update({"src": "comment", "at": main[0], "by": main[1], "text": main[2]})
        upd = [x for x in items if x[0] > main[0] and CRIT_UPDATE.search(x[2]) and not CRIT_NEG.search(x[2]) and crit_score(x[2]) >= 2][:2]
        out["upd"] = [{"at": a, "by": b, "text": comment_text(t, 220)} for a, b, t in upd]
        for _, _, t in upd:  # бюджет из более позднего комментария — только если там прямо «бюджет: …»
            b = budget_of(t, strict=True)
            if b:
                out["budget"] = b
                break
        else:
            out["budget"] = budget_of(main[2])
    else:
        dc = comment_text(deal_comment)
        dc = re.sub(r"^.*?ManyChat event:\s*\S+\s*", "", dc, flags=re.S | re.I) if "manychat" in dc.lower() else dc
        if crit_score(dc) >= 3:
            out.update({"src": "deal", "text": dc, "budget": budget_of(dc)})
        else:
            out["src"] = None
    return out


def _num(s):
    return int(re.sub(r"\D", "", s))


def parse_bid(title):
    """Наша максимальная ставка из названия задачи: (сумма с добивкой, добивка, валюта) или (0, 0, cur)."""
    t = BBCODE.sub(" ", title or "")
    cur = "CAD" if CAD_WORD.search(t) else "USD"
    m = BID_KW.search(t) or BID_BEFORE_KW.search(t) or BID_BANG.search(t) or BID_AFTER_VIN.search(t)
    if not m:
        return 0, 0, cur
    base = _num(m.group(1))
    if not 300 <= base <= 300000:
        return 0, 0, cur
    rest = t[m.end():]
    add = 0
    if not BID_INCL.search(rest) and not BID_NO_ADD.search(rest):
        a = BID_ADD.search(rest)
        if a and int(a.group(1)) < base:
            add = int(a.group(1))
    return base + add, add, cur


def bidcars_lot(title, description):
    """Лот в формате bid.cars: Copart США → «1-<лот>», IAAI США → «0-<сток>». Иначе (src, None)."""
    text = f"{title or ''} {description or ''}"
    if re.search(r"copart\.ca|ca\.iaai\.com|~CA\b|Imp_\d", text, re.I):
        return "ca", None
    m = re.search(r"copart\.com/lot/(\d{6,9})", text, re.I)
    if m:
        return "copart", "1-" + m.group(1)
    if re.search(r"iaai\.com", text, re.I):
        clean = VIN.sub(" ", (title or "").upper())
        st = re.findall(r"(?<!\d)(\d{8})(?!\d)", clean)
        return "iaai", ("0-" + st[0]) if st else None
    if re.search(r"manheim", text, re.I):
        return "manheim", None
    return "other", None


def load_finals():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), FINALS_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"Финальные ставки: файл не прочитан ({type(e).__name__})")
        return {}

DAY_MS = 86_400_000
PAUSE = 0.35  # секунд между запросами (лимит Bitrix24 ~2 запроса/сек)

ROOT = os.path.dirname(os.path.abspath(__file__))
SITE_DIR = os.path.join(ROOT, "site")


# ---------------------------------------------------------------- Bitrix REST
class Bitrix:
    def __init__(self, webhook):
        if not webhook:
            sys.exit("Не задан BITRIX_WEBHOOK")
        self.base = webhook.rstrip("/") + "/"
        m = re.match(r"(https?://[^/]+)", self.base)
        self.portal = m.group(1) if m else ""
        self.calls = 0

    def call(self, method, params=None):
        body = json.dumps(params or {}).encode()
        for attempt in range(6):
            req = urllib.request.Request(self.base + method + ".json", data=body,
                                         headers={"Content-Type": "application/json"})
            try:
                time.sleep(PAUSE)
                self.calls += 1
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                text = e.read().decode(errors="replace")
                if e.code in (429, 503) or "QUERY_LIMIT_EXCEEDED" in text:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError(f"{method}: HTTP {e.code} {text[:300]}")
            except (urllib.error.URLError, TimeoutError):
                time.sleep(3 * (attempt + 1))
        raise RuntimeError(f"{method}: не удалось после повторов")

    def all(self, method, params=None):
        """Все страницы списка (по 50)."""
        params = dict(params or {})
        out, start = [], 0
        while True:
            params["start"] = start
            r = self.call(method, params)
            if "error" in r:
                raise RuntimeError(f"{method}: {r.get('error')} {r.get('error_description')}")
            res = r.get("result")
            if isinstance(res, dict):
                res = res.get("tasks", res.get("items", []))
            out.extend(res or [])
            if "next" not in r:
                return out
            start = r["next"]

    def batch(self, cmds):
        """cmds: {name: (method, params)} — до 50 команд за раз."""
        q = {name: m + "?" + php_query(p) for name, (m, p) in cmds.items()}
        r = self.call("batch", {"halt": 0, "cmd": q})
        res = r.get("result", {})
        return res.get("result", {}), res.get("result_next", {}), res.get("result_error", {})


def php_query(params):
    """{'filter': {'ID': [1,2]}} → filter[ID][0]=1&filter[ID][1]=2 (как http_build_query в PHP)."""
    pairs = []

    def walk(prefix, v):
        if isinstance(v, dict):
            for k, x in v.items():
                walk(f"{prefix}[{k}]" if prefix else str(k), x)
        elif isinstance(v, (list, tuple)):
            for i, x in enumerate(v):
                walk(f"{prefix}[{i}]", x)
        else:
            pairs.append((prefix, "" if v is None else str(v)))

    walk("", params)
    return urllib.parse.urlencode(pairs)


def ms(s):
    if not s:
        return None
    try:
        return int(dt.datetime.fromisoformat(s).timestamp() * 1000)
    except ValueError:
        return None


PHONE_IN_TASK = re.compile(r"(?<![\w+])(\+\d[\d\s\-()]{8,}\d|(?:38)?0\d{2}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2})(?!\w)")


def task_title(s):
    """Название задачи без телефонов клиента; лоты (8 цифр) и VIN оставляем."""
    s = PHONE_IN_TASK.sub("", s or "")
    s = re.sub(r"\s+", " ", s).strip()
    return re.sub(r"(\s*[-—–,;:/|]\s*)+$", "", s).strip()


def clean_title(s):
    """Название сделки без телефонов клиента (любая группа цифр, где 9+ цифр)."""
    s = re.sub(r"\+?\(?\d[\d\s\-().]{6,}\d", lambda m: "" if len(re.sub(r"\D", "", m.group(0))) >= 9 else m.group(0), s or "")
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"(\s*[-—–,;:/|]\s*)+$", "", s)
    return re.sub(r"^(\s*[-—–,;:/|]\s*)+", "", s).strip()


def region_of_text(text):
    for code, rx in REGION_WORDS.items():
        if rx.search(text or ""):
            return code
    return None


def chunks(seq, n=50):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def phones9(text):
    return {p for p in (re.sub(r"\D", "", x)[-9:] for x in PHONE.findall(text or "")) if len(p) == 9}


def vins(text):
    up = (text or "").upper()
    return {v for v in VIN.findall(up) if re.search(r"\d", v) and re.search(r"[A-Z]", v)}


# ---------------------------------------------------------------- сбор данных
def task_chat_comments(bx, deal_ids):
    """Ответы в задачах, привязанных к сделкам (чат задачи), — в том же виде, что комментарии ленты.
    Нужно право вебхука «im» (Чаты и уведомления); без него просто пропускаем."""
    log = lambda *a: print(*a, flush=True)
    task_deals = {}
    for part in chunks(deal_ids, 50):
        for a in bx.all("crm.activity.list", {
                "filter": {"OWNER_TYPE_ID": 2, "OWNER_ID": part, "PROVIDER_ID": "CRM_TASKS_TASK"},
                "select": ["ID", "OWNER_ID", "ASSOCIATED_ENTITY_ID"]}):
            if a.get("ASSOCIATED_ENTITY_ID"):
                task_deals.setdefault(str(a["ASSOCIATED_ENTITY_ID"]), set()).add(str(a["OWNER_ID"]))
    chat_deals = {}
    for part in chunks(sorted(task_deals), 50):
        for tk in bx.all("tasks.task.list", {"filter": {"ID": part}, "select": ["ID", "CHAT_ID"]}):
            ch = tk.get("chatId") or tk.get("CHAT_ID")
            if ch and str(ch) != "0":
                chat_deals.setdefault(str(ch), set()).update(task_deals.get(str(tk.get("id") or tk.get("ID")), ()))
    out, n_msg, info = {}, 0, {"tasks": len(task_deals), "chats": len(chat_deals)}

    def add(ch, msgs):
        nonlocal n_msg
        for m in msgs:
            if not m.get("author_id"):  # системные сообщения («создал задачу» и т.п.)
                continue
            files = (m.get("params") or {}).get("FILE_ID") if isinstance(m.get("params"), dict) else None
            text = m.get("text") or ("[файл]" if files else "")
            if not text:
                continue
            n_msg += 1
            item = {"ID": f"t{m.get('id')}", "CREATED": m.get("date"), "AUTHOR_ID": str(m["author_id"]),
                    "COMMENT": text, "SRC": "task"}
            for did in chat_deals[ch]:
                out.setdefault(did, []).append(item)

    chats = sorted(chat_deals)
    try:
        for part in chunks(chats, 50):
            res, _, err = bx.batch({f"c{ch}": ("im.dialog.messages.get", {"DIALOG_ID": f"chat{ch}", "LIMIT": 50}) for ch in part})
            if err and not res:
                raise RuntimeError(str(list(err.values())[0])[:200])
            for key, r in res.items():
                ch, msgs = key[1:], (r or {}).get("messages") or []
                add(ch, msgs)
                while len(msgs) == 50:  # длинный чат — догружаем более ранние сообщения
                    r2 = bx.call("im.dialog.messages.get", {"DIALOG_ID": f"chat{ch}", "LIMIT": 50,
                                                            "LAST_ID": min(m["id"] for m in msgs)})
                    msgs = (r2.get("result") or {}).get("messages") or []
                    add(ch, msgs)
    except RuntimeError as e:
        log(f"Ответы в задачах недоступны (добавьте вебхуку право «Чаты и уведомления» / im): {e}")
        info["error"] = "no_access"
        return {}, info
    info["messages"] = n_msg
    log(f"Ответов в задачах сделок: {n_msg} (задач {len(task_deals)}, чатов {len(chat_deals)})")
    return out, info


def deposits_by_day(bx, now_ms, dep_stages, current):
    """Сколько сделок было в депозитных стадиях на конец каждого дня (по Киеву), по ответственным.
    Восстанавливаем по истории стадий; сегодня — текущее состояние."""
    from zoneinfo import ZoneInfo
    log = lambda *a: print(*a, flush=True)
    kyiv = ZoneInfo("Europe/Kyiv")
    dep = set(dep_stages)
    today = dt.datetime.fromtimestamp(now_ms / 1000, kyiv).date()
    first = today - dt.timedelta(days=DAILY_DAYS)
    out = {}
    try:
        ever = {str(h["OWNER_ID"]) for h in bx.all("crm.stagehistory.list", {
            "entityTypeId": 2, "filter": {"STAGE_ID": dep_stages}, "select": ["OWNER_ID"]})}
        hist = {}
        for part in chunks(sorted(ever, key=int), 50):
            for h in bx.all("crm.stagehistory.list", {
                    "entityTypeId": 2, "filter": {"OWNER_ID": [int(x) for x in part]},
                    "select": ["OWNER_ID", "STAGE_ID", "CREATED_TIME"]}):
                t = ms(h.get("CREATED_TIME"))
                if t:
                    hist.setdefault(str(h["OWNER_ID"]), []).append((t, str(h.get("STAGE_ID"))))
        owner = {}
        for part in chunks(sorted(hist, key=int), 50):
            for d in bx.all("crm.deal.list", {"filter": {"ID": part}, "select": ["ID", "ASSIGNED_BY_ID"]}):
                owner[str(d["ID"])] = str(d.get("ASSIGNED_BY_ID") or "")
    except RuntimeError as e:
        log(f"Депозиты по дням: история стадий недоступна: {e}")
        return {}
    # концы дней (23:59:59 по Киеву) от first до вчера
    ends = []
    day = first
    while day < today:
        e = dt.datetime.combine(day, dt.time(23, 59, 59), kyiv)
        ends.append((day.isoformat(), int(e.timestamp() * 1000)))
        day += dt.timedelta(days=1)
    for i, evs in hist.items():
        who = owner.get(i)
        if not who:
            continue  # сделка удалена
        evs.sort()
        k = 0
        stage = None
        for dkey, end in ends:
            while k < len(evs) and evs[k][0] <= end:
                stage = evs[k][1]
                k += 1
            if stage in dep:
                row = out.setdefault(dkey, {})
                row[who] = row.get(who, 0) + 1
    cur = {}
    for d in current:
        w = str(d["ASSIGNED_BY_ID"])
        cur[w] = cur.get(w, 0) + 1
    out[today.isoformat()] = cur
    first_ev = min((e[0] for evs in hist.values() for e in evs), default=None)
    for dkey, end in ends:
        if first_ev and end >= first_ev:  # до начала истории в Bitrix24 данных нет — день не заполняем
            out.setdefault(dkey, {})
    log(f"Депозиты по дням: сделок в истории {len(hist)}, сегодня {sum(cur.values())}")
    return out


def collect(bx, now_ms):
    log = lambda *a: print(*a, flush=True)
    dep_stages = [s for s, _ in STAGES]

    # поле «Направление» в сделке (если его заведут в Bitrix24) — главный источник
    dir_field, dir_map = None, {}
    try:
        deal_fields = bx.call("crm.deal.fields").get("result") or {}
    except RuntimeError as e:
        log(f"Поля сделки не прочитаны: {e}")
        deal_fields = {}
    for code, f in deal_fields.items():
        label = f.get("formLabel") or f.get("listLabel") or f.get("title") or ""
        if code.startswith("UF_") and re.search(r"направлени", label, re.I):
            dir_field = code
            dir_map = {str(i["ID"]): region_of_text(i.get("VALUE")) for i in f.get("items") or []}
            log(f"Поле направления: {code} «{label}»")
            break
    car_field = next((c for c, f in deal_fields.items() if c.startswith("UF_") and
                      (f.get("formLabel") or f.get("listLabel") or f.get("title") or "").strip().lower() == "марка/модель"), None)
    year_field = next((c for c, f in deal_fields.items() if c.startswith("UF_") and
                       (f.get("formLabel") or f.get("listLabel") or f.get("title") or "").strip().lower() == "год"), None)
    select = ["ID", "TITLE", "STAGE_ID", "ASSIGNED_BY_ID", "DATE_CREATE", "MOVED_TIME", "CONTACT_ID"]
    if dir_field:
        select.append(dir_field)
    buy_fields = [(c, (f.get("formLabel") or f.get("listLabel") or f.get("title") or "").strip())
                  for c, f in deal_fields.items() if c.startswith("UF_") and
                  (f.get("formLabel") or f.get("listLabel") or f.get("title") or "").strip().lower()
                  in ("номер лота", "покупная стоимость", "название аукциона", "дата покупки", "автомобиль оплачен")]
    dep_select = select + ["COMMENTS"] + [f for f in (car_field, year_field) if f] + [c for c, _ in buy_fields]

    # 1) депозиты в работе
    deals = bx.all("crm.deal.list", {
        "filter": {"CATEGORY_ID": CATEGORY_ID, "STAGE_ID": dep_stages},
        "select": dep_select,
    })
    dep_set = {d["ID"] for d in deals}
    log(f"Депозитов: {len(deals)}")

    # 2) выигранные: сделки, перешедшие в стадию выигрыша за WIN_DAYS дней (по истории стадий)
    win_since = dt.datetime.fromtimestamp((now_ms - WIN_DAYS * DAY_MS) / 1000, dt.timezone.utc)
    win_time = {}
    try:
        for h in bx.all("crm.stagehistory.list", {
                "entityTypeId": 2,
                "filter": {"STAGE_ID": WIN_STAGE, ">=CREATED_TIME": win_since.strftime("%Y-%m-%dT%H:%M:%S")},
                "select": ["OWNER_ID", "CREATED_TIME"]}):
            i, t = str(h["OWNER_ID"]), ms(h.get("CREATED_TIME"))
            if t and i not in dep_set:
                win_time[i] = min(win_time.get(i, t), t)
    except RuntimeError as e:
        log(f"История стадий недоступна: {e}")
    wins = []
    for part in chunks(sorted(win_time), 50):
        wins += bx.all("crm.deal.list", {"filter": {"ID": part}, "select": select})
    log(f"Выигранных за {WIN_DAYS} дн.: {len(wins)}")

    all_deals = deals + wins
    ids = [d["ID"] for d in all_deals]
    all_set = set(ids)

    # когда сделка впервые попала в депозитные стадии
    dep_start = {}
    for part in chunks(ids, 50):
        try:
            for h in bx.all("crm.stagehistory.list", {
                    "entityTypeId": 2, "filter": {"OWNER_ID": [int(x) for x in part], "STAGE_ID": dep_stages},
                    "select": ["OWNER_ID", "CREATED_TIME"]}):
                i, t = str(h["OWNER_ID"]), ms(h.get("CREATED_TIME"))
                if t:
                    dep_start[i] = min(dep_start.get(i, t), t)
        except RuntimeError as e:
            log(f"История стадий недоступна: {e}")
            break

    # звонки (Ringostat пишет их как дела-звонки CRM)
    calls = []
    for part in chunks(ids, 50):
        calls += bx.all("crm.activity.list", {
            "filter": {"OWNER_TYPE_ID": 2, "OWNER_ID": part, "TYPE_ID": 2},
            "select": ["ID", "OWNER_ID", "DIRECTION", "START_TIME", "END_TIME", "RESPONSIBLE_ID"],
        })
    log(f"Звонков: {len(calls)}")

    # комментарии — пачками по 50 сделок, потом догружаем длинные
    comments = {i: [] for i in ids}
    for part in chunks(ids, 50):
        cmds = {f"d{i}": ("crm.timeline.comment.list", {
            "filter": {"ENTITY_TYPE": "deal", "ENTITY_ID": i},
            "select": ["ID", "CREATED", "AUTHOR_ID", "COMMENT"]}) for i in part}
        res, nxt, err = bx.batch(cmds)
        for key, items in res.items():
            comments[key[1:]] = list(items or [])
        for key in nxt:
            i = key[1:]
            comments[i] = bx.all("crm.timeline.comment.list", {
                "filter": {"ENTITY_TYPE": "deal", "ENTITY_ID": i},
                "select": ["ID", "CREATED", "AUTHOR_ID", "COMMENT"]})
        if err:
            log("Ошибки комментариев:", list(err)[:5])
    log(f"Комментариев: {sum(len(v) for v in comments.values())}")
    # ответы в задачах сделки тоже считаем комментариями
    tc, task_chat_info = task_chat_comments(bx, ids)
    for i, items in tc.items():
        if i in comments:
            comments[i].extend(items)

    # ключи для сопоставления задач со сделками: VIN / лот из комментариев, телефон клиента
    by_vin, by_lot, by_phone = {}, {}, {}
    for d in all_deals:
        for c in comments[d["ID"]]:
            t = c.get("COMMENT") or ""
            for v in vins(t):
                by_vin.setdefault(v, set()).add(d["ID"])
            for l in LOT_IN_LINK.findall(t):
                by_lot.setdefault(l, set()).add(d["ID"])
    contact_ids = sorted({d["CONTACT_ID"] for d in all_deals if d.get("CONTACT_ID") not in (None, "", "0")})
    contact_phones = {}
    for part in chunks(contact_ids, 50):
        for c in bx.all("crm.contact.list", {"filter": {"ID": part}, "select": ["ID", "PHONE"]}):
            contact_phones[c["ID"]] = {re.sub(r"\D", "", p.get("VALUE", ""))[-9:] for p in c.get("PHONE") or []}
    for d in all_deals:
        for p in contact_phones.get(d.get("CONTACT_ID"), ()):
            if len(p) == 9:
                by_phone.setdefault(p, set()).add(d["ID"])

    since = dt.datetime.fromtimestamp((now_ms - TASKS_LOOKBACK_DAYS * DAY_MS) / 1000, dt.timezone.utc)

    def match_group(group_id, side=True):
        tasks = bx.all("tasks.task.list", {
            "filter": {"GROUP_ID": group_id, ">=CREATED_DATE": since.strftime("%Y-%m-%d")},
            "select": ["ID", "TITLE", "DESCRIPTION", "CREATED_DATE", "DEADLINE", "UF_CRM_TASK", "CREATED_BY", "RESPONSIBLE_ID"],
        })
        for t in (tasks if side else []):  # задачи без сделки в поле CRM — для вкладки «Задачи без CRM»
            cr = ms(t.get("createdDate"))
            if cr and cr >= tasklist_from:  # список задач по дням: [id, проект, создана (сек), кто, название, сделка]
                deal = next((x[2:] for x in (t.get("ufCrmTask") or []) if str(x).startswith("D_")), "")
                tasklist.append([int(t.get("id")), group_id, cr // 1000, str(t.get("createdBy") or ""),
                                 task_title(t.get("title") or "")[:90], int(deal) if deal.isdigit() else 0])
            if group_id == TORG_GROUP_ID and cr and cr >= bids_from:  # вкладка «Ставки»
                when = ms(t.get("deadline")) or cr
                src, lot = bidcars_lot(t.get("title"), t.get("description"))
                amount, add, cur = parse_bid(t.get("title"))
                fin = (finals.get("lots") or {}).get(lot) if lot else None
                bids.append({"id": int(t.get("id")), "m": str(t.get("createdBy") or ""), "ts": when // 1000,
                             "t": task_title(t.get("title") or "")[:120], "src": src, "lot": lot,
                             "bid": amount, "add": add, "cur": cur,
                             "fin": (fin or {}).get("f"), "fst": (fin or {}).get("s"), "fd": (fin or {}).get("d")})
            if not (t.get("ufCrmTask") or []) and cr and cr >= nocrm_from:
                nocrm.append({"id": str(t.get("id")), "g": group_id, "t": task_title(t.get("title") or "")[:160],
                              "m": str(t.get("createdBy") or ""), "mn": (t.get("creator") or {}).get("name") or "",
                              "rn": (t.get("responsible") or {}).get("name") or "", "cr": cr})
        side and task_log.extend((group_id, ms(t.get("createdDate")), str(t.get("createdBy") or "")) for t in tasks)
        found, linked = {}, 0
        for t in tasks:
            text = f"{t.get('title') or ''} {t.get('description') or ''}"
            hits = set()
            crm = t.get("ufCrmTask") or []
            if crm:
                linked += 1
            for x in crm:
                if x.startswith("D_") and x[2:] in all_set:
                    hits.add(x[2:])
            for v in vins(text):
                hits |= by_vin.get(v, set())
            for l in LOT_8.findall(text):
                hits |= by_lot.get(l, set())
            for p in phones9(text):
                hits |= by_phone.get(p, set())
            created = ms(t.get("createdDate"))
            if created is None:
                continue
            for i in hits:
                found.setdefault(i, []).append(created)
        log(f"Проект {group_id}: задач {len(tasks)}, привязано к CRM {linked}, найдено сделок {len(found)}")
        return found, {"tasks": len(tasks), "linked": linked}

    task_log = []  # (проект, когда создана, кто поставил) — для статистики по дням
    from zoneinfo import ZoneInfo
    nocrm_from = int(dt.datetime.combine(dt.date.fromisoformat(NOCRM_FROM), dt.time(0, 0),
                                         ZoneInfo("Europe/Kyiv")).timestamp() * 1000)
    nocrm = []
    tasklist = []
    tasklist_from = now_ms - TASKLIST_DAYS * DAY_MS
    bids, bids_from, finals = [], now_ms - BIDS_DAYS * DAY_MS, load_finals()
    torgs, torg_stat = match_group(TORG_GROUP_ID)
    calcs, calc_stat = match_group(CALC_GROUP_ID)
    checks = {}  # «Передача на ОР»: проверки/осмотры по Китаю, Корее, Европе
    for g in CHECK_GROUP_IDS:
        for k, v in match_group(g, side=False)[0].items():
            checks.setdefault(k, []).extend(v)
    pickups = match_group(PICKUP_GROUP_ID, side=False)[0]

    # менеджеры и офисы: все активные сотрудники продаж/реализации/B2B + ответственные по сделкам
    deps = {d["ID"]: d for d in bx.all("department.get", {})}
    def under(dep_id, roots):
        seen, x = set(), str(dep_id)
        while x and x not in seen:
            if x in roots:
                return True
            seen.add(x)
            x = str(deps.get(x, {}).get("PARENT") or "")
        return False
    team_deps = [int(i) for i in deps if under(i, TEAM_ROOT_DEPARTMENTS)]
    users_raw = []
    if team_deps:
        users_raw += bx.all("user.get", {"ACTIVE": True, "UF_DEPARTMENT": team_deps})
    have = {str(u["ID"]) for u in users_raw}
    mgr_ids = sorted({d["ASSIGNED_BY_ID"] for d in all_deals}, key=int)
    missing = [m for m in mgr_ids if str(m) not in have]
    for part in chunks(missing, 50):
        users_raw += bx.all("user.get", {"ID": part})
    clean = lambda s: re.sub(r"\s+", " ", (s or "").strip())
    users = {}
    for u in users_raw:
        dep = str((u.get("UF_DEPARTMENT") or [""])[0])
        parent = deps.get(dep, {}).get("PARENT")
        users[str(u["ID"])] = {
            "n": clean(f"{u.get('LAST_NAME') or ''} {u.get('NAME') or ''}") or f"ID {u['ID']}",
            "pos": clean(u.get("WORK_POSITION")),
            "office": clean(deps.get(dep, {}).get("NAME")) or "—",
            "grp": clean(deps.get(str(parent), {}).get("NAME")) if parent else "",
            "team": under(dep, TEAM_ROOT_DEPARTMENTS),
            "real": under(dep, REALIZATION_DEPARTMENTS),  # менеджер отдела реализации
        }
    for m in mgr_ids:  # уволенные / недоступные
        users.setdefault(str(m), {"n": f"ID {m}", "pos": "", "office": "—", "grp": "", "team": False})
    log(f"Сотрудников в списке: {len(users)}")

    # итог по каждой сделке
    calls_by = {}
    for c in calls:
        calls_by.setdefault(c["OWNER_ID"], []).append(c)
    last = lambda a: max(a) if a else None
    n30 = lambda a: sum(1 for t in a if t and t >= now_ms - 30 * DAY_MS)

    def analyse(d):
        i, mgr = d["ID"], d["ASSIGNED_BY_ID"]
        call_t, talk_t = [], []
        for c in calls_by.get(i, []):
            s, e = ms(c.get("START_TIME")), ms(c.get("END_TIME"))
            if s is None:
                continue
            call_t.append(s)
            if e and (e - s) / 1000 >= TALK_MIN_SEC:
                talk_t.append(s)
        com_t, sel_t = [], []
        reg = {k: 0.0 for k in REGION_LINKS}  # «очки» направления по комментариям
        for c in comments[i]:
            text = c.get("COMMENT") or ""
            if SYSTEM_COMMENT.search(text):
                continue
            t = ms(c.get("CREATED"))
            w = 2 if t and t >= now_ms - REGION_RECENT_DAYS * DAY_MS else 1  # свежие комментарии важнее
            for code, rx in REGION_LINKS.items():
                reg[code] += 0.3 * w * len(rx.findall(text))
            plain = BBCODE.sub(" ", URL.sub(" ", text))
            for code, rx in REGION_KW.items():
                for m in rx.finditer(plain):
                    ctx = plain[max(0, m.start() - 30):m.end() + 30]
                    reg[code] += (-1 if REGION_NEG.search(ctx) else 1) * w
            if str(c.get("AUTHOR_ID")) == str(mgr):
                com_t.append(t)
            if CAR_LINK.search(text):
                sel_t.append(t)
        # направление: поле → название и комментарии → ссылки → США по умолчанию
        dir_code, dir_src = None, "auto"
        if dir_field:
            v = d.get(dir_field)
            v = v[0] if isinstance(v, list) and v else v
            dir_code = dir_map.get(str(v)) if v else None
            if dir_code:
                dir_src = "field"
        if not dir_code:
            for code, rx in REGION_KW.items():
                if rx.search(d.get("TITLE") or ""):
                    reg[code] += 10  # направление в названии сделки — сильный признак
            best = max(reg.values())
            if best > 0:
                top = [k for k, n in reg.items() if n == best]
                dir_code = "usa" if "usa" in top else top[0]
        if not dir_code:
            dir_code, dir_src = "usa", "default"
        return {"call": call_t, "talk": talk_t, "com": com_t, "sel": sel_t,
                "torg": torgs.get(i, []), "calc": calcs.get(i, []), "chk": checks.get(i, []),
                "dir": dir_code, "dirSrc": dir_src}

    def count_between(ts, a, b):
        return sum(1 for t in ts if t and (a is None or t >= a) and (b is None or t <= b))

    # «Передача на ОР»: машину уже выиграли/купили — такие депозиты не считаем
    won_by_contact = {}
    contact_ids = sorted({str(d.get("CONTACT_ID")) for d in deals if d.get("CONTACT_ID")}, key=int)
    for part in chunks(contact_ids, 50):
        for flt, label in (({"CATEGORY_ID": 0, "STAGE_ID": ["7", "WON"]}, "другая сделка клиента «Выиграли»"),
                           ({"CATEGORY_ID": 3}, "сделка клиента в «Логистике»")):
            for x in bx.all("crm.deal.list", {"filter": dict(flt, CONTACT_ID=part),
                                              "select": ["ID", "CONTACT_ID", "STAGE_ID", "DATE_CREATE"]}):
                if str(x.get("STAGE_ID")).split(":")[-1] in ("LOSE", "APOLOGY"):
                    continue
                won_by_contact.setdefault(str(x.get("CONTACT_ID")), []).append((ms(x.get("DATE_CREATE")) or 0, label))

    def won_reason(d, start):
        since_dep = (start or 0) - 3 * DAY_MS
        if any(t >= since_dep for t in pickups.get(d["ID"], [])):
            return "задача в «1.3 Pick Up»"
        for c, label in buy_fields:
            v = d.get(c)
            if v not in (None, "", [], "0", "N", 0, False):
                return f"заполнено «{label}»"
        for cr, label in won_by_contact.get(str(d.get("CONTACT_ID")), []):
            if cr >= since_dep:
                return label
        return None

    rows = []
    for d in deals:
        i, x = d["ID"], analyse(d)
        start = dep_start.get(i) or ms(d.get("DATE_CREATE"))
        tot = {k: count_between(x[k], start, None) for k in ("call", "talk", "com", "sel", "torg", "calc")}
        rows.append({
            "id": int(i), "t": clean_title(d.get("TITLE")), "st": d["STAGE_ID"], "m": int(d["ASSIGNED_BY_ID"]),
            "dir": x["dir"], "dirSrc": x["dirSrc"],
            "cr": ms(d.get("DATE_CREATE")), "mv": ms(d.get("MOVED_TIME")), "ds": start,
            "call": {"last": last(x["call"]), "lastTalk": last(x["talk"]), "n30": n30(x["call"]), "talk30": n30(x["talk"])},
            "com": {"last": last(x["com"]), "n30": n30(x["com"])},
            "sel": {"last": last(x["sel"]), "n30": n30(x["sel"])},
            "torg": {"last": last(x["torg"]), "n30": n30(x["torg"])},
            "calc": {"last": last(x["calc"]), "n30": n30(x["calc"])},
            "chk": {"last": last(x["chk"]), "n30": n30(x["chk"])},  # проверки Корея/Китай/Европа
            "won": won_reason(d, start),  # машину уже выиграли/купили → не в «Передачу на ОР»
            "real": bool((users.get(str(d["ASSIGNED_BY_ID"])) or {}).get("real")),  # депозит уже на реализации
            "tot": tot,  # сколько всего с момента попадания в депозит
            "crit": client_criteria(comments.get(i, []), d.get("COMMENTS"),
                                    d.get(car_field) if car_field else None, d.get(year_field) if year_field else None),
        })

    win_rows = []
    for d in wins:
        i, x = d["ID"], analyse(d)
        won = win_time[i]
        start = dep_start.get(i)
        tot = {k: count_between(x[k], start, won) for k in ("call", "talk", "com", "sel", "torg", "calc")}
        win_rows.append({
            "id": int(i), "t": clean_title(d.get("TITLE")), "m": int(d["ASSIGNED_BY_ID"]),
            "dir": x["dir"], "dirSrc": x["dirSrc"], "won": won, "ds": start, "tot": tot,
        })

    # статистика по дням: кто сколько сделал (Киев). Звонки/комментарии/подборы — по депозитам и выигранным,
    # торги/просчёты — все задачи в проектах по постановщику.
    from zoneinfo import ZoneInfo
    kyiv = ZoneInfo("Europe/Kyiv")
    day_of = lambda ts: dt.datetime.fromtimestamp(ts / 1000, kyiv).strftime("%Y-%m-%d")
    since_daily = now_ms - DAILY_DAYS * DAY_MS
    daily = {}
    def bump(ts, who, idx):
        if not ts or ts < since_daily or not who:
            return
        row = daily.setdefault(day_of(ts), {}).setdefault(str(who), [0, 0, 0, 0, 0, 0])
        row[idx] += 1  # 0 звонки, 1 разговоры, 2 комментарии, 3 подборы, 4 торги, 5 просчёты
    deal_mgr = {d["ID"]: d["ASSIGNED_BY_ID"] for d in all_deals}
    for c in calls:
        s, e = ms(c.get("START_TIME")), ms(c.get("END_TIME"))
        who = c.get("RESPONSIBLE_ID") or deal_mgr.get(c.get("OWNER_ID"))
        bump(s, who, 0)
        if s and e and (e - s) / 1000 >= TALK_MIN_SEC:
            bump(s, who, 1)
    for i, items in comments.items():
        for c in items:
            text = c.get("COMMENT") or ""
            if SYSTEM_COMMENT.search(text):
                continue
            ts, who = ms(c.get("CREATED")), c.get("AUTHOR_ID")
            bump(ts, who, 2)
            if CAR_LINK.search(text):
                bump(ts, who, 3)
    for gid, ts, who in task_log:
        bump(ts, who, 4 if gid == TORG_GROUP_ID else 5)

    return {
        "generated": now_ms,
        "portal": bx.portal,
        "stages": [{"id": s, "name": n} for s, n in STAGES],
        "users": users,
        "deals": rows,
        "wins": win_rows,
        "nocrm": sorted(nocrm, key=lambda x: -x["cr"]),
        "nocrmFrom": nocrm_from,
        "tasks": sorted(tasklist, key=lambda x: -x[2]),
        "bids": sorted(bids, key=lambda x: -x["ts"]),
        "finalsUpdated": finals.get("updated"),
        "daily": daily,
        "depd": deposits_by_day(bx, now_ms, dep_stages, deals),
        "winDays": WIN_DAYS,
        "meta": {"torg": torg_stat, "calc": calc_stat, "taskChat": task_chat_info, "api_calls": bx.calls},
    }


# ---------------------------------------------------------------- шифрование
def encrypt(data: bytes, password: str, iterations=250_000):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations).derive(password.encode())
    ct = AESGCM(key).encrypt(iv, data, None)  # шифротекст + тег, как ждёт WebCrypto
    b = lambda x: base64.b64encode(x).decode()
    return {"v": 1, "iter": iterations, "salt": b(salt), "iv": b(iv), "ct": b(ct)}


def decrypt(pkg, password):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    b = base64.b64decode
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=b(pkg["salt"]),
                     iterations=pkg["iter"]).derive(password.encode())
    return AESGCM(key).decrypt(b(pkg["iv"]), b(pkg["ct"]), None)


# ---------------------------------------------------------------- история (для «к вчера»)
def site_url():
    if os.environ.get("SITE_URL"):
        return os.environ["SITE_URL"].rstrip("/") + "/"
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}/"
    return None


SEED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history", "seed.enc.json")


def _decrypt_any(pkg, passwords):
    """Расшифровать первым подходящим паролем (новый, затем прежний - см. смену пароля в README, раздел 5)."""
    error = None
    for password in passwords:
        try:
            return json.loads(decrypt(pkg, password))
        except Exception as e:  # не тот пароль
            error = e
    raise error or ValueError("нет пароля")


def _fetch_site_data(url, attempts=3):
    """Опубликованный data.enc.json. None - файла на сайте ещё нет (первый запуск, новый адрес).
    Сайт не ответил (сеть, 5xx) - после нескольких попыток запуск останавливается: иначе один сбой сети
    стёр бы всю историю. На сайте остаются прежние данные, следующий запуск (через час) попробует снова."""
    error = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(f"{url}data.enc.json?t={int(time.time())}", headers={"Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            error = e
        except Exception as e:  # обрыв связи, таймаут, битый ответ
            error = e
        if attempt + 1 < attempts:
            time.sleep(10 * (attempt + 1))
    sys.exit(f"История: сайт не ответил ({type(error).__name__}) - запуск остановлен, чтобы не потерять историю")


def load_previous(passwords):
    """Прошлые данные (снимки, статистика по дням) берём из уже опубликованного data.enc.json — без коммитов.
    ``passwords`` - пароль, которым шифруем сейчас, и (при смене пароля) прежний: история читается любым из них
    и дальше пишется новым. Если на сайте данных ещё нет (например, сразу после переноса репозитория на другой
    аккаунт — адрес сайта меняется), берём сохранённую копию из history/seed.enc.json, если она есть в репозитории."""
    if isinstance(passwords, str):
        passwords = [passwords]
    passwords = [p for p in (passwords or []) if p]
    if not passwords:
        return {}
    url = site_url()
    if url:
        pkg = _fetch_site_data(url)
        if pkg is None:
            print("История: на сайте данных ещё нет")
        else:
            try:
                prev = _decrypt_any(pkg, passwords)
                print(f"История: загружено снимков {len(prev.get('hist') or [])}, дней статистики {len(prev.get('daily') or {})}")
                return prev
            except Exception as e:  # пароль сменили без перешифровки (README, раздел 5)
                print(f"История: с сайта не расшифровалась ({type(e).__name__})")
    if os.path.exists(SEED_FILE):
        try:
            with open(SEED_FILE, encoding="utf-8") as f:
                prev = _decrypt_any(json.load(f), passwords)
            print(f"История: взята из {os.path.relpath(SEED_FILE)} — дней статистики {len(prev.get('daily') or {})}")
            return prev
        except Exception as e:
            print(f"История: копия не прочиталась ({type(e).__name__})")
    print("История: начинаем заново")
    return {}


def merge_daily(prev, cur, now_ms):
    """Сегодня и вчера пересчитываем; более ранние дни берём из прошлых данных —
    тогда в них остаются клиенты, которые с тех пор ушли из депозитов."""
    from zoneinfo import ZoneInfo
    kyiv = ZoneInfo("Europe/Kyiv")
    today = dt.datetime.fromtimestamp(now_ms / 1000, kyiv).date()
    keep_from = (today - dt.timedelta(days=DAILY_KEEP_DAYS)).isoformat()
    fresh_from = (today - dt.timedelta(days=1)).isoformat()
    out = {}
    for day, v in (prev or {}).items():
        if keep_from <= day < fresh_from:
            out[day] = v
    for day, v in cur.items():
        if day >= fresh_from or day not in out:
            out[day] = v
        else:
            # прошлый день: по каждому менеджеру и показателю берём большее из сохранённого и пересчитанного —
            # так не теряются ушедшие из депозитов клиенты и подхватываются новые источники (ответы в задачах)
            old = out[day]
            out[day] = {u: [max(a, b) for a, b in zip(old.get(u, [0] * 6), v.get(u, [0] * 6))]
                        for u in set(old) | set(v)}
    return {d: out[d] for d in sorted(out) if d >= keep_from}


def merge_depd(prev, cur, now_ms):
    """Депозиты по дням: пересчитанные дни заменяют сохранённые, более старые берём из прошлых данных."""
    from zoneinfo import ZoneInfo
    today = dt.datetime.fromtimestamp(now_ms / 1000, ZoneInfo("Europe/Kyiv")).date()
    keep_from = (today - dt.timedelta(days=DAILY_KEEP_DAYS)).isoformat()
    out = {d: v for d, v in (prev or {}).items() if d >= keep_from}
    out.update(cur)
    return {d: out[d] for d in sorted(out) if d >= keep_from}


def snapshot(data):
    """Компактный снимок: возраст последнего действия в часах (-1 = не было)."""
    g = data["generated"]
    h = lambda t: -1 if t is None else round((g - t) / 3_600_000)
    return {"g": g, "x": [[d["id"], d["m"], d["st"], h(d["call"]["last"]), h(d["call"]["lastTalk"]),
                           h(d["com"]["last"]), h(d["sel"]["last"]), h(d["torg"]["last"]), h(d["calc"]["last"]),
                           d.get("dir", "usa")]
                          for d in data["deals"]]}


def merge_history(hist, snap):
    """Почасовые снимки за последние ~сутки + один снимок в день (первый за день по Киеву)."""
    from zoneinfo import ZoneInfo
    kyiv = ZoneInfo("Europe/Kyiv")
    day = lambda g: dt.datetime.fromtimestamp(g / 1000, kyiv).strftime("%Y-%m-%d")
    all_snaps = sorted([s for s in hist if isinstance(s, dict) and "g" in s] + [snap], key=lambda s: s["g"])
    now = snap["g"]
    keep, seen_days = [], set()
    for s in all_snaps:
        d = day(s["g"])
        recent = now - s["g"] <= HIST_HOURLY_KEEP_H * 3_600_000
        first_of_day = d not in seen_days and now - s["g"] <= HIST_DAILY_KEEP_D * DAY_MS
        seen_days.add(d)
        if recent or first_of_day:
            keep.append(s)
    return keep


def or_level(r, now_ms):
    """Светофор «Передача на ОР»: "red", "yellow" или None.
    Красный — больше OR_RED_DAYS дней в депозите и OR_IDLE_DAYS+ дней не было торгов/проверок;
    жёлтый — с OR_YELLOW_FROM-го дня в депозите и OR_IDLE_DAYS+ дней не было торгов/проверок."""
    if r.get("st") == "UC_23XX7W" or not r.get("ds") or r.get("won") or r.get("real"):
        return None
    acts = [t for t in ((r.get("torg") or {}).get("last"), (r.get("chk") or {}).get("last")) if t]
    idle = (now_ms - max(acts + [r["ds"]])) / DAY_MS
    dep = (now_ms - r["ds"]) / DAY_MS
    if idle < OR_IDLE_DAYS:
        return None
    if dep > OR_RED_DAYS:
        return "red"
    return "yellow" if dep >= OR_YELLOW_FROM - 1 else None


def tg_send(text):
    token, chat = os.environ.get("TG_BOT_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not token or not chat:
        return False
    body = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=20) as r:
            return bool(json.loads(r.read().decode()).get("ok"))
    except Exception as e:
        print(f"Telegram: сообщение не отправлено ({type(e).__name__})")
        return False


def notify_or(data, prev, now_ms):
    """«Передача на ОР»: о депозитах, которые впервые стали жёлтыми/красными, — сообщение в Telegram.
    Кому уже писали, хранится в данных сайта (orSent), повторно не пишем."""
    import html
    from zoneinfo import ZoneInfo
    rank = {"yellow": 1, "red": 2}
    rows = {str(r["id"]): r for r in data.get("deals") or []}
    cur = {}
    for i, r in rows.items():
        lv = or_level(r, now_ms)
        if lv:
            cur[i] = lv
    red, yellow = sum(v == "red" for v in cur.values()), sum(v == "yellow" for v in cur.values())
    print(f"Передача на ОР: красных {red}, жёлтых {yellow}")
    if not os.environ.get("TG_BOT_TOKEN") or not os.environ.get("TG_CHAT_ID"):
        print("Передача на ОР: Telegram не настроен (секреты TG_BOT_TOKEN и TG_CHAT_ID), сообщения не отправляются")
        return
    site = (site_url() + "#or") if site_url() else ""
    sent = prev.get("orSent")
    data["orSent"] = cur
    if sent is None:  # первый запуск (или история не загрузилась): одна сводка вместо рассылки по всем сразу
        tg_send(f"<b>Передача на ОР</b>: сейчас 🔴 {red} и 🟡 {yellow} депозитов — список на сайте, "
                f"вкладка «Передача на ОР». Дальше буду писать о новых.\n{site}")
        return
    new = [i for i, lv in cur.items() if rank[lv] > rank.get(sent.get(i), 0)]
    if not new:
        return
    users, portal, kyiv = data.get("users") or {}, data.get("portal") or "", ZoneInfo("Europe/Kyiv")
    lines = []
    for i in sorted(new, key=lambda k: (-rank[cur[k]], rows[k]["ds"])):
        r = rows[i]
        u = users.get(str(r.get("m"))) or {}
        acts = [t for t in ((r.get("torg") or {}).get("last"), (r.get("chk") or {}).get("last")) if t]
        last_act = dt.datetime.fromtimestamp(max(acts) / 1000, kyiv).strftime("%d.%m") if acts else "не было"
        dep = int((now_ms - r["ds"]) // DAY_MS)
        icon = "🔴" if cur[i] == "red" else "🟡"
        lines.append(f'{icon} <a href="{portal}/crm/deal/details/{i}/">#{i}</a> {html.escape((r.get("t") or "")[:60])} — '
                     f'{html.escape(u.get("n") or "")}{" (" + html.escape(u["office"]) + ")" if u.get("office") else ""}'
                     f' · в депозите {dep} дн · последний торг/проверка: {last_act}')
    head = ("<b>Передача на ОР — новые депозиты</b>\n"
            f"🔴 больше {OR_RED_DAYS} дней в депозите и {OR_IDLE_DAYS}+ дней без торгов/проверок — передать на ОР\n"
            f"🟡 {OR_IDLE_DAYS}+ дней без торгов/проверок — обсудить с РОПом")
    for k in range(0, len(lines), 15):
        tg_send(head + "\n\n" + "\n".join(lines[k:k + 15]) + (f"\n\n{site}" if k + 15 >= len(lines) else ""))


def main():
    bx = Bitrix(os.environ.get("BITRIX_WEBHOOK", ""))
    now_ms = int(time.time() * 1000)
    t0 = time.time()
    data = collect(bx, now_ms)
    # Смена пароля без потери истории (README, раздел 5): пока задан DASH_PASSWORD_NEXT, данные шифруются им,
    # а прошлые данные читаются и новым, и прежним паролем (DASH_PASSWORD).
    old_password = os.environ.get("DASH_PASSWORD")
    password = os.environ.get("DASH_PASSWORD_NEXT") or old_password
    prev = load_previous([password, old_password])
    data["hist"] = merge_history(prev.get("hist") or [], snapshot(data))
    data["daily"] = merge_daily(prev.get("daily"), data.get("daily") or {}, now_ms)
    data["depd"] = merge_depd(prev.get("depd"), data.get("depd") or {}, now_ms)
    try:
        notify_or(data, prev, now_ms)  # «Передача на ОР» → Telegram
    except Exception as e:
        print(f"Передача на ОР: ошибка уведомлений ({type(e).__name__}: {e})")
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    os.makedirs(SITE_DIR, exist_ok=True)
    enc_path, plain_path = os.path.join(SITE_DIR, "data.enc.json"), os.path.join(SITE_DIR, "data.json")
    if password:
        with open(enc_path, "w") as f:
            json.dump(encrypt(raw, password), f)
        if os.path.exists(plain_path):
            os.remove(plain_path)
        print(f"Записан {enc_path} (зашифрован)")
    else:
        with open(plain_path, "wb") as f:
            f.write(raw)
        print(f"ВНИМАНИЕ: DASH_PASSWORD не задан, записан открытый {plain_path}")
    print(f"Готово за {time.time() - t0:.0f} с, запросов к API: {bx.calls}")


if __name__ == "__main__":
    main()
