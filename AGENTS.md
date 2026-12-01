# Telegram-бот Dayla

Репозиторий содержит клиент Telegram на Python 3.12 и aiogram. Команда `python -m bot.main` регистрирует меню в Telegram, включает polling и запускает доставку напоминаний. Параметры читает `bot/config.py` из окружения или `.env`. Для запуска нужны `TOKEN`, `BOT_API_TOKEN` и доступный по `BACKEND_URL` сервер.

## Карта кода

- `bot/main.py` задаёт порядок роутеров и список команд. В `bot/handlers/` модуль `account.py` ведёт привязку аккаунта и настройки, `agenda.py` отвечает за планы, статусы и переносы, `chat.py` обрабатывает диалог и вложения, `group.py` принимает обращения из групп, `notifications.py` доставляет уведомления и обрабатывает их кнопки.
- `bot/services/backend.py` содержит HTTP-клиент Dayla. Его общая сессия передаёт `X-Bot-Token`, а методы для чата и разбора изображений используют увеличенный таймаут. Адрес веб-приложения получает `bot/services/site.py`.
- `bot/services/speech.py` распознаёт аудио, `bot/services/text_extractors.py` извлекает текст документов. Форматирование сообщений сосредоточено в `bot/templates/messages.py`, клавиатуры — в `bot/keyboards.py`.

## Проверка

Из корня репозитория установи зависимости в окружение разработки командой `python -m pip install -r requirements-dev.txt`. Запусти `python -m pytest -q`. Тестовые токены подставляет `tests/conftest.py`. Контрактный тест включается через `DAYLA_CONTRACT_URL`, регистрирует пользователя и меняет его расписание. Используй для него тестовый экземпляр Backend с согласованным `BOT_API_TOKEN`.
