import json
import re
import psycopg2
import os
from dotenv import load_dotenv
from gigachat import GigaChat
from gigachat.models import Chat, Messages, MessagesRole
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": os.getenv("DB_PORT", "5432"),
    "dbname": os.getenv("DB_NAME", "bank_subscriptions"),
    "user": os.getenv("DB_USER", "postgres"),
    "password": os.getenv("DB_PASSWORD", ""),
}
GIGACHAT_CREDENTIALS = os.getenv("GIGACHAT_CREDENTIALS", "").strip()
USE_AI_FORMATTER = True

FALLBACK_PRICES = {
    "Т-Банк Pro": 299.0,
    "Т-Банк Premium": 2990.0,
    "СберПрайм": 399.0,
    "Альфа-Смарт": 399.0,
    "Alfa Only": 2990.0,
    "ВТБ Плюс": 349.0,
    "ВТБ Привилегия": 3990.0,
    "Газпром Бонус Плюс": 399.0,
    "ОТП Premium": 2800.0,
    "Совкомбанк Оптима": 399.0,
    "Халва.Десятка": 399.0,
    "Яндекс Плюс": 449.0,
    "МТС Premium": 299.0,
    "Уралсиб Подписки": 199.0,
    "Пакет от X5": 199.0,
    "Orange Premium Club": 3990.0,
    "Premium Banking": 2500.0,
    "Магнит Плюс Премиум": 99.0,
}

CAT_TITLES = {
    "savings": "Накопления",
    "cashback": "Кэшбэк",
    "transfers": "Переводы и валюта",
    "mobile": "Связь",
    "streaming": "Кино, музыка и книги",
    "delivery": "Доставка и продукты",
    "travel": "Путешествия",
    "installment": "Рассрочка и кредиты",
    "investments": "Инвестиции",
    "insurance": "Страхование и медицина",
    "business": "Для ИП и бизнеса",
    "lifestyle": "Рестораны, такси и партнёры",
    "tariff": "Тарифы и условия",
    "service": "Сервис и безопасность",
}


def get_connection():
    if DATABASE_URL.strip():
        return psycopg2.connect(DATABASE_URL.strip())
    return psycopg2.connect(**DB_CONFIG)


def clean_text(text: str) -> str:
    if not text:
        return ""
    text = (
        str(text)
        .replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&quot;", '"')
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )
    text = re.sub(r"[\u00a0\u202f\u2009]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_for_dedup(value: str) -> str:
    value = str(value or "").lower().replace("ё", "е")
    value = re.sub(r"[^а-яa-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def is_garbage(text: str) -> bool:
    if not text or len(text) < 6:
        return True
    if re.search(r"[A-Za-z0-9+/=]{35,}", text):
        return True
    return False


def format_benefits_with_ai(sub_name: str, bank_name: str, raw_benefits: list[dict]) -> list[dict]:
    if not USE_AI_FORMATTER or not GIGACHAT_CREDENTIALS:
        return fallback_format_benefits(raw_benefits)

    # Для краткой карточки в UI отбираем топ-40 самых информативных (core + цифры)
    ranked = sorted(
        raw_benefits,
        key=lambda b: (
            0 if b.get("benefit_type") == "core" else 1,
            0 if b.get("value_numeric") is not None else 1,
            len(b.get("conditions", "")),
        ),
    )
    compact_raw = [
        f"[{b.get('category')} | {b.get('benefit_type', 'core')}] {clean_text(b.get('conditions', ''))}"
        for b in ranked[:40]
        if not is_garbage(b.get("conditions", ""))
    ]

    prompt = (
        f"Подписка: {bank_name} — {sub_name}.\n"
        f"Условия с сайта:\n" + "\n".join(compact_raw) + "\n\n"
        "ЗАДАЧА: Выбери 5 самых главных и понятных преимуществ подписки и оформи их лаконично "
        "(1 короткое предложение на пункт, с конкретными цифрами %, ₽, ГБ, минутами, проходами).\n"
        "Последним пунктом (если есть партнёрские скидки) выдели скидку с type='discount'.\n"
        "Верни СТРОГО валидный JSON-массив без лишнего текста:\n"
        '[{"category": "Накопления", "type": "core", "text": "8% годовых по накопительному счёту"}, '
        '{"category": "Скидка", "type": "discount", "text": "Скидка 30% на онлайн-кинотеатры"}]'
    )

    try:
        with GigaChat(
            credentials=GIGACHAT_CREDENTIALS,
            scope="GIGACHAT_API_PERS",
            model="GigaChat",
            verify_ssl_certs=False,
        ) as giga:
            resp = giga.chat(
                Chat(
                    messages=[
                        Messages(
                            role=MessagesRole.SYSTEM,
                            content="Ты редактор финтех-сервиса. Пишешь максимально кратко, чётко и однообразно. Возвращаешь только JSON.",
                        ),
                        Messages(role=MessagesRole.USER, content=prompt),
                    ],
                    temperature=0.1,
                )
            )
            raw = resp.choices[0].message.content.strip()
            match = re.search(r"\[.*\]", raw, re.DOTALL)
            if match:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, list) and len(parsed) > 0:
                    return parsed[:5]
    except Exception as e:
        print(f"  [AI Warning для {sub_name}] {e} -> локальное оформление")

    return fallback_format_benefits(raw_benefits)


def fallback_format_benefits(raw_benefits: list[dict]) -> list[dict]:
    result, seen_cats, discounts = [], set(), []
    for b in raw_benefits:
        cond = clean_text(b.get("conditions", ""))
        if is_garbage(cond):
            continue
        b_type = b.get("benefit_type", "core")
        cat = b.get("category", "cashback")
        short_cond = cond[:110].rstrip() + ("..." if len(cond) > 110 else "")
        if b_type == "discount":
            discounts.append(short_cond)
        elif cat not in seen_cats and len(result) < 4:
            seen_cats.add(cat)
            result.append({"category": CAT_TITLES.get(cat, "Условия"), "type": "core", "text": short_cond})
    if discounts:
        result.append({"category": "Скидка", "type": "discount", "text": discounts[0]})
    return result


def init_db(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            id SERIAL PRIMARY KEY,
            bank_name VARCHAR(100) NOT NULL,
            subscription_name VARCHAR(150) NOT NULL,
            source_url TEXT,
            price_monthly NUMERIC(10, 2) NOT NULL,
            price_is_dictionary BOOLEAN NOT NULL DEFAULT FALSE,
            trial_period_days INT,
            ai_formatted_json TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    cur.execute("""
        ALTER TABLE subscriptions
        ADD COLUMN IF NOT EXISTS ai_formatted_json TEXT;
        ALTER TABLE subscriptions
        ADD COLUMN IF NOT EXISTS price_is_dictionary BOOLEAN NOT NULL DEFAULT FALSE;
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS benefits (
            id SERIAL PRIMARY KEY,
            subscription_id INT NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
            category VARCHAR(50) NOT NULL,
            benefit_type VARCHAR(20) DEFAULT 'core',
            section VARCHAR(120),
            title VARCHAR(255),
            value_numeric NUMERIC(12, 2),
            unit VARCHAR(30),
            conditions TEXT NOT NULL
        );
    """)
    cur.execute("""
        ALTER TABLE benefits
        ADD COLUMN IF NOT EXISTS benefit_type VARCHAR(20) DEFAULT 'core';
    """)
    cur.execute("""
        ALTER TABLE benefits
        ADD COLUMN IF NOT EXISTS section VARCHAR(120);
    """)
    cur.execute("""
        ALTER TABLE benefits
        ALTER COLUMN unit TYPE VARCHAR(30);
    """)


def load_data():
    with open("subscriptions_raw.json", "r", encoding="utf-8") as f:
        subscriptions = json.load(f)

    conn = get_connection()
    cur = conn.cursor()
    try:
        init_db(cur)
        cur.execute("TRUNCATE TABLE subscriptions RESTART IDENTITY CASCADE;")

        loaded_subs = 0
        loaded_benefits = 0

        seen_subscriptions = set()
        for sub in subscriptions:
            bank_name = clean_text(sub.get("bank_name"))
            sub_name = clean_text(sub.get("subscription_name"))
            subscription_key = (normalize_for_dedup(bank_name), normalize_for_dedup(sub_name))
            if subscription_key in seen_subscriptions:
                continue
            seen_subscriptions.add(subscription_key)

            benefits = sub.get("benefits", [])
            if not benefits:
                continue

            price = sub.get("price_monthly")
            price_is_dictionary = price is None
            if price_is_dictionary:
                price = FALLBACK_PRICES.get(sub_name, 299.0)

            print(f"Оформляем и грузим: {bank_name} — {sub_name} ({len(benefits)} записей)...")
            formatted_cards = format_benefits_with_ai(sub_name, bank_name, benefits)

            cur.execute(
                """
                INSERT INTO subscriptions (
                    bank_name, subscription_name, source_url, price_monthly,
                    price_is_dictionary, trial_period_days, ai_formatted_json
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """,
                (
                    bank_name,
                    sub_name,
                    sub.get("source_url"),
                    float(price),
                    price_is_dictionary,
                    sub.get("trial_period_days"),
                    json.dumps(formatted_cards, ensure_ascii=False),
                ),
            )
            sub_id = cur.fetchone()[0]
            loaded_subs += 1

            seen_benefits = set()
            for b in benefits:
                cond = clean_text(b.get("conditions"))
                title = clean_text(b.get("title"))[:250]
                section = clean_text(b.get("section") or "")[:115] or None
                unit = clean_text(b.get("unit") or "")[:28] or None
                if is_garbage(cond) or is_garbage(title):
                    continue
                benefit_key = normalize_for_dedup(cond)
                if not benefit_key or benefit_key in seen_benefits:
                    continue
                seen_benefits.add(benefit_key)

                cur.execute(
                    """
                    INSERT INTO benefits (
                        subscription_id, category, benefit_type, section, title, value_numeric, unit, conditions
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
                    """,
                    (
                        sub_id,
                        b.get("category") or "service",
                        b.get("benefit_type", "core"),
                        section,
                        title,
                        b.get("value_numeric"),
                        unit,
                        cond,
                    ),
                )
                loaded_benefits += 1

        conn.commit()
        print(f"\nГотово! В PostgreSQL загружено подписок: {loaded_subs}, записей в benefits: {loaded_benefits}.")
    except Exception as e:
        conn.rollback()
        print(f"Ошибка при загрузке в PostgreSQL: {e}")
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    load_data()
