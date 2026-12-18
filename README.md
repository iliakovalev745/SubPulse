# SubPulse

## Установка зависимостей
```bash
python -m venv .venv
# Windows:
.venv\\Scripts\\activate
# Linux/macOS:
source .venv/bin/activate
pip install -r requirements.txt
```

## Настройка
Файл `.env` находится рядом с `app.py` и `load_to_db.py`. В нём заданы параметры PostgreSQL и GigaChat. Не публикуйте `.env` в репозитории; шаблон без секретов — `.env.example`.

## Загрузка данных и запуск
```bash
python load_to_db.py
python app.py
```
Откройте http://127.0.0.1:8000

`load_to_db.py` пересоздаёт содержимое таблиц подписок при загрузке исходного `subscriptions_raw.json`.
