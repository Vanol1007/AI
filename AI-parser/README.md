# Football Stats Scraper

Универсальный парсер для сбора футбольной статистики с любых сайтов.

## Возможности

- ✅ Поддержка статических и SPA сайтов
- ✅ Обход защиты через браузер
- ✅ Извлечение данных с помощью ИИ и регулярных выражений
- ✅ Кэширование результатов
- ✅ Поддержка профилей и батч-обработки
- ✅ Полная обработка ошибок
- ✅ Расчет стоимости запросов к OpenAI

## Установка

```bash
# Клонирование репозитория
git clone <repository>
cd football-scraper

# Создание виртуального окружения
python -m venv venv
source venv/bin/activate  # Linux/Mac
# или
venv\Scripts\activate  # Windows

# Установка зависимостей
pip install -r requirements.txt

# Установка Playwright браузеров
playwright install chromium

# Создание .env файла
cp .env.example .env
