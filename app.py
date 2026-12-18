from difflib import get_close_matches
import json
import os
import re
from typing import Optional
from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel
from gigachat import GigaChat
from gigachat.models import Chat, Messages, MessagesRole
import psycopg2
from psycopg2.extras import RealDictCursor

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

CATEGORY_ORDER = [
    "discounts",
    "cashback",
    "savings",
    "transfers",
    "delivery",
    "streaming",
    "mobile",
    "travel",
    "installment",
    "lifestyle",
    "service",
    "insurance",
    "investments",
    "business",
    "tariff",
]


def _category_sort_key(benefit: dict):
    cat = "discounts" if benefit.get("benefit_type") == "discount" else (benefit.get("category") or "service")
    try:
        idx = CATEGORY_ORDER.index(cat)
    except ValueError:
        idx = len(CATEGORY_ORDER)
    return (idx, cat, benefit.get("id") or 0)


def get_connection():
    if DATABASE_URL.strip():
        return psycopg2.connect(DATABASE_URL.strip())
    return psycopg2.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=os.getenv("DB_PORT", "5432"),
        dbname=os.getenv("DB_NAME", "bank_subscriptions"),
        user=os.getenv("DB_USER", "postgres"),
        password=os.getenv("DB_PASSWORD", ""),
    )

def fetch_all_subscriptions():
    conn = get_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute("""
            ALTER TABLE subscriptions
            ADD COLUMN IF NOT EXISTS price_is_dictionary BOOLEAN NOT NULL DEFAULT FALSE;
        """)
        conn.commit()
        cur.execute("""
            SELECT id, bank_name, subscription_name, source_url,
                   price_monthly, price_is_dictionary, trial_period_days, ai_formatted_json
            FROM subscriptions
            ORDER BY price_monthly ASC NULLS LAST;
        """)
        subs = cur.fetchall()

        cur.execute("""
            SELECT id, subscription_id, category,
                   COALESCE(benefit_type, 'core') AS benefit_type,
                   section, title, value_numeric, unit, conditions
            FROM benefits;
        """)  # <-- добавили section в SELECT
        benefits = cur.fetchall()

        by_sub = {}
        for s in subs:
            formatted = []
            if s.get("ai_formatted_json"):
                try:
                    formatted = json.loads(s["ai_formatted_json"])
                except Exception:
                    formatted = []

            by_sub[s["id"]] = {
                "id": s["id"],
                "bank_name": s["bank_name"],
                "subscription_name": s["subscription_name"],
                "source_url": s["source_url"],
                "price_monthly": float(s["price_monthly"]),
                "price_is_dictionary": bool(s.get("price_is_dictionary", False)),
                "price_label": f"{float(s['price_monthly']):g} ₽/мес",
                "price_note": "Точная цена в ЛК" if s.get("price_is_dictionary") else None,
                "trial_period_days": s["trial_period_days"],
                "formatted_benefits": formatted,
                "benefits": [],
            }

        for b in benefits:
            sid = b["subscription_id"]
            if sid in by_sub:
                by_sub[sid]["benefits"].append({
                    "id": b["id"],
                    "category": b["category"],
                    "benefit_type": b["benefit_type"],
                    "section": b.get("section"),  # <-- добавили сюда
                    "title": b["title"],
                    "value_numeric": float(b["value_numeric"]) if b["value_numeric"] is not None else None,
                    "unit": b["unit"],
                    "conditions": b["conditions"],
                })
        for sub in by_sub.values():
            sub["benefits"].sort(key=_category_sort_key)
        return list(by_sub.values())
    finally:
        cur.close()
        conn.close()


app = FastAPI(title="SubPulse — Подбор банковских подписок")

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bank_subscriptions.db")
GIGACHAT_CREDENTIALS = os.getenv("GIGACHAT_CREDENTIALS", "").strip()
AI_API_KEY = GIGACHAT_CREDENTIALS

CATEGORY_LABELS = {
    "all": "Любая категория",
    "cashback": "Кэшбэк",
    "savings": "Накопления и вклады",
    "transfers": "Переводы",
    "streaming": "Кино и музыка",
    "delivery": "Доставка",
    "mobile": "Связь",
    "travel": "Путешествия",
    "installment": "Рассрочка",
}

INTENT_KEYWORDS = {
    "streaming": ["музык", "кино", "фильм", "сериал", "книг", "окко", "okko", "звук", "кион", "kion", "wink", "иви", "кинопоиск", "литрес"],
    "savings": ["вклад", "накопительн", "сбережен", "годовых", "процент на остаток", "сейв", "ставк"],
    "cashback": ["кэшбэк", "кешбэк", "кешбек", "бонус", "спасибо"],
    "transfers": ["перевод", "сбп", "наличн", "банкомат", "без комиссии"],
    "delivery": ["доставк", "самокат", "купер", "лавка", "еда", "маркет", "продукт", "супермаркет", "пятёрочк", "перекрёсток"],
    "mobile": ["связ", "гигабайт", "гб", "минут", "сим", "мобайл", "интернет"],
    "travel": ["путешеств", "бизнес-зал", "аэропорт", "страховк", "мили", "отел", "авиа"],
    "installment": ["рассрочк", "сплит", "частями", "халва"],
}

STOP_WORDS = {"хочу", "нужно", "нужен", "нужна", "найди", "найти", "покажи", "подбери", "подписка", "подписки", "подписку", "банк", "банка", "чтобы", "было", "для", "или", "мне", "есть"}

def normalize_for_dedup(value: str) -> str:
    value = str(value or "").lower().replace("ё", "е")
    value = re.sub(r"[^а-яa-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def deduplicate_subscriptions(subscriptions: list[dict]) -> list[dict]:
    """Убирает повторные подписки и одинаковые преимущества, сохраняя исходный порядок."""
    result = []
    seen_subscriptions = set()
    for sub in subscriptions:
        sub_key = (
            normalize_for_dedup(sub.get("bank_name")),
            normalize_for_dedup(sub.get("subscription_name")),
        )
        if sub_key in seen_subscriptions:
            continue
        seen_subscriptions.add(sub_key)

        unique_benefits = []
        seen_benefits = set()
        for benefit in sub.get("benefits", []):
            benefit_key = (
                sub_key[0],
                sub_key[1],
                normalize_for_dedup(benefit.get("conditions")),
            )
            if not benefit_key[2] or benefit_key in seen_benefits:
                continue
            seen_benefits.add(benefit_key)
            unique_benefits.append(benefit)
        sub["benefits"] = unique_benefits

        unique_formatted = []
        seen_formatted = set()
        for benefit in sub.get("formatted_benefits", []):
            benefit_key = normalize_for_dedup(benefit.get("text"))
            if not benefit_key or benefit_key in seen_formatted:
                continue
            seen_formatted.add(benefit_key)
            unique_formatted.append(benefit)
        sub["formatted_benefits"] = unique_formatted
        result.append(sub)
    return result


def matches_explicit_criteria(sub: dict, req: "RecommendRequest", category: str) -> bool:
    if category != "all" and not any(b.get("category") == category for b in sub.get("benefits", [])):
        return False

    # Если пользователь указал конкретный процент в текстовом запросе
    # (например, «кэшбэк 10%»), требуем точного совпадения значения.
    query_percent_match = re.search(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*%", req.ai_query)
    if query_percent_match:
        requested_percent = float(query_percent_match.group(1).replace(",", "."))
        if category != "all":
            percent_values = [
                float(b["value_numeric"]) for b in sub.get("benefits", [])
                if b.get("category") == category
                and str(b.get("unit") or "").strip().lower() in {"%", "процент", "процентов"}
                and b.get("value_numeric") is not None
            ]
            if not any(abs(value - requested_percent) < 0.000001 for value in percent_values):
                return False

    if req.min_percent is not None:
        values = [
            float(b["value_numeric"]) for b in sub.get("benefits", [])
            if b.get("category") == "savings"
            and str(b.get("unit") or "").strip().lower() in {"%", "процент", "процентов"}
            and b.get("value_numeric") is not None
        ]
        if not values or max(values) < req.min_percent:
            return False
    if req.max_price is not None and sub.get("price_monthly") is not None:
        if float(sub["price_monthly"]) > req.max_price:
            return False
    if req.trial_only and not sub.get("trial_period_days"):
        return False
    return True

CANONICAL_TERMS = sorted({term.lower().replace("ё", "е") for words in INTENT_KEYWORDS.values() for term in words})


class RecommendRequest(BaseModel):
    category: str = "all"
    max_price: Optional[float] = None
    min_percent: Optional[float] = None  # Минимальный % по накопительному счёту
    trial_only: bool = False
    ai_query: str = ""


def _correct_word_typo(word: str) -> str:
    norm = word.lower().replace("ё", "е")
    if len(norm) < 4 or norm in STOP_WORDS or norm in CANONICAL_TERMS:
        return word
    matches = get_close_matches(norm, CANONICAL_TERMS, n=1, cutoff=0.75)
    return matches[0] if matches else word


def normalize_query_typos(text: str) -> str:
    if not text.strip():
        return text
    return re.sub(r"[а-яёa-z0-9]{4,}", lambda m: _correct_word_typo(m.group(0)), text, flags=re.IGNORECASE)


def detect_query_category(ai_query: str, selected_category: str) -> str:
    if selected_category != "all" or not ai_query.strip():
        return selected_category
    q_lower = normalize_query_typos(ai_query).lower().replace("ё", "е")
    best_cat, best_hits = "all", 0
    for cat, keywords in INTENT_KEYWORDS.items():
        hits = sum(1 for kw in keywords if kw in q_lower)
        if hits > best_hits:
            best_hits, best_cat = hits, cat
    return best_cat


def score_subscription(sub: dict, req: RecommendRequest, effective_category: str) -> dict:
    score = 45.0
    max_savings_pct = 0.0
    q_words = [
        w for w in re.findall(r"[а-яёa-z0-9]{3,}", normalize_query_typos(req.ai_query).lower())
        if w not in STOP_WORDS
    ]

    for b in sub["benefits"]:
        cond_lower = b["conditions"].lower()
        val = b["value_numeric"]
        unit = (b["unit"] or "").lower()
        is_core = b.get("benefit_type") == "core"

        if effective_category != "all" and b["category"] == effective_category:
            score += 8 if is_core else 3

        for w in q_words:
            if w[:5] in cond_lower:
                score += 7 if is_core else 3

        # Ищем максимальный процент именно по накопительному счёту / вкладам
        if b["category"] == "savings" and unit == "%" and val is not None:
            if val > max_savings_pct:
                max_savings_pct = val

    # Фильтр по минимальному % по накопительному счёту
    if req.min_percent is not None:
        if max_savings_pct >= req.min_percent:
            score += 25
        else:
            score -= 30

    # Фильтр по бюджету
    if req.max_price is not None:
        if sub["price_monthly"] <= req.max_price:
            score += 18
        else:
            score -= 25

    # Фильтр по пробному периоду
    if req.trial_only:
        score += 15 if sub["trial_period_days"] else -25

    match_pct = max(25, min(98, int(score)))
    return {
        **sub,
        "total_benefits_in_db": len(sub["benefits"]),
        "max_savings_percent": max_savings_pct if max_savings_pct > 0 else None,
        "match_score": match_pct,
        "_raw_score": score,
    }


def ask_ai_advisor(req: RecommendRequest, ranked_subs: list[dict], effective_category: str) -> Optional[dict]:
    if not GIGACHAT_CREDENTIALS:
        return None
    compact_db = [
        {
            "id": s["id"],
            "bank": s["bank_name"],
            "name": s["subscription_name"],
            "price": s["price_monthly"],
            "trial_days": s["trial_period_days"],
            "highlights": [f"{x['category']}: {x['text']}" for x in s["formatted_benefits"][:4]],
        }
        for s in ranked_subs[:8]
    ]
    prompt = (
        f"Категория: {CATEGORY_LABELS.get(effective_category, 'Любая')}. "
        f"Бюджет до: {req.max_price or 'любой'} ₽. "
        f"Мин. % по накопительному счёту: {req.min_percent or 'любой'}%. "
        f"Запрос пользователя: «{req.ai_query or 'Подбери лучшие подписки'}».\n"
        f"Подписки:\n{json.dumps(compact_db, ensure_ascii=False)}\n\n"
        "Верни СТРОГО валидный JSON: "
        '{"ai_summary": "краткая рекомендация на 2 предложения с указанием 1-2 лучших подписок и их цены", "ranked_ids": [id от лучшей к худшей]}'
    )
    try:
        with GigaChat(credentials=GIGACHAT_CREDENTIALS, scope="GIGACHAT_API_PERS", model="GigaChat", verify_ssl_certs=False) as giga:
            resp = giga.chat(Chat(messages=[
                Messages(role=MessagesRole.SYSTEM, content="Ты финансовый аналитик по банковским подпискам РФ. Отвечай кратко и строго по переданным данным."),
                Messages(role=MessagesRole.USER, content=prompt),
            ], temperature=0.2))
            raw = resp.choices[0].message.content.strip()
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            return json.loads(m.group(0)) if m else None
    except Exception as e:
        print(f"[GigaChat Warning] {e}")
        return None


@app.get("/")
def serve_ui():
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"))


@app.get("/api/meta")
def get_meta():
    return {"categories": CATEGORY_LABELS, "ai_enabled": bool(AI_API_KEY)}


@app.get("/api/subscriptions")
def get_all_subscriptions():
    return {"subscriptions": fetch_all_subscriptions()}


@app.post("/api/recommend")
def recommend(req: RecommendRequest):
    subs = deduplicate_subscriptions(fetch_all_subscriptions())
    if not subs:
        return {"ai_used": False, "ai_summary": "База данных пуста. Запустите load_to_db.py.", "results": []}

    # Снимок исходного порядка до любых оценок/сортировок.
    original_subs = [dict(sub) for sub in subs]
    effective_category = detect_query_category(req.ai_query, req.category)

    # Явные критерии — это фильтры, а не повод подбирать похожие варианты.
    matched_subs = [
        sub for sub in subs
        if matches_explicit_criteria(sub, req, effective_category)
    ]
    criteria_were_set = (
        effective_category != "all"
        or req.min_percent is not None
        or req.max_price is not None
        or req.trial_only
        or re.search(r"(?<!\d)\d+(?:[.,]\d+)?\s*%", req.ai_query) is not None
    )
    if criteria_were_set and not matched_subs:
        for item in original_subs:
            item.pop("_raw_score", None)
        return {
            "ai_used": False,
            "ai_summary": "Подходящих подписок по заданному критерию не найдено.",
            "results": original_subs,
        }

    # При наличии критериев ранжируем только точные совпадения.
    scored = [score_subscription(s, req, effective_category) for s in matched_subs]
    scored.sort(key=lambda x: (-x["_raw_score"], x["price_monthly"]))

    ai_used, ai_summary = False, ""
    if AI_API_KEY and (req.ai_query.strip() or req.min_percent is not None or req.max_price is not None or effective_category != "all"):
        ai_res = ask_ai_advisor(req, scored, effective_category)
        if ai_res:
            ai_used = True
            ai_summary = ai_res.get("ai_summary", "")
            order = {sid: idx for idx, sid in enumerate(ai_res.get("ranked_ids", []))}
            scored.sort(key=lambda x: order.get(x["id"], 999))

    if not ai_summary:
        best = scored[0]
        ai_summary = f"Под ваш запрос лучше всего подходит подписка «{best['subscription_name']}» от {best['bank_name']} ({best['price_label']})."

    for item in scored:
        item.pop("_raw_score", None)

    return {"ai_used": ai_used, "ai_summary": ai_summary, "results": scored}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)
