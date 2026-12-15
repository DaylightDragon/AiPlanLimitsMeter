# Сервер синхронизации OpenCode Limits Meter

Мини-бэкенд для синхронизации дневных процентов между устройствами. Это одна
Vercel-функция на Node.js без npm-зависимостей: она хранит в Redis (Upstash)
по одному маленькому JSON на устройство — последние 10 дней, где сегодняшняя
запись перезаписывается до конца дня.

Сервер **полностью автономный**: его можно поднять в своём аккаунте Vercel со
своим Upstash Redis (или на другом хостинге) — он не зависит от чужого проекта,
токена или базы. В репозитории нет никаких секретов.

## API

- `GET /api/health` — публичная проверка: `{ "ok": true }`.
- `GET /api/sync` — с заголовком `Authorization: Bearer <SYNC_TOKEN>` возвращает
  `{ "devices": { "<device_id>": { "name": "...", "updated": ..., "days": { "YYYY-MM-DD": 1.46 } } } }`.
- `POST /api/sync` — тело:
  ```json
  {
    "device": "my-laptop",
    "name": "Ноутбук",
    "day_start_hour": 5,
    "days": { "2026-12-15": 1.46, "2026-12-14": 2.10 }
  }
  ```
  Перезаписывает только поле этого устройства в Redis-хеше `oc-limits:devices`
  и возвращает все устройства одним ответом. Сервер оставляет не более 10
  последних календарных дней на устройство.
- Ошибки: `401` — неверный/отсутствующий токен, `400` — плохой запрос,
  `503` — не настроены env или Redis недоступен.

## Переменные окружения

| Переменная | Назначение |
| --- | --- |
| `SYNC_TOKEN` | Общий секрет: клиент шлёт его в `Authorization: Bearer ...`. Обязателен. |
| `KV_REST_API_URL`, `KV_REST_API_TOKEN` | Upstash Redis REST (такие имена задаёт интеграция Upstash в Vercel Marketplace). |
| `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN` | Альтернативные имена, если Upstash создан напрямую на upstash.com. |

Функция принимает любую из двух пар для Redis.

### Зачем `.env.example`

`server/.env.example` — это **только шаблон для локальной разработки**
(`vercel dev`). В нём пустые/фиктивные значения и имена переменных:

```bash
cd server
cp .env.example .env.local     # .env.local в .gitignore — в git не попадёт
# заполнить .env.local своими значениями
vercel dev                      # локальный сервер на http://localhost:3000
```

Для продакшена `.env.local` не нужен: переменные задаются в облаке —
в **Vercel Project Settings → Environment Variables** или через `vercel env add`
(см. ниже). Реальный `.env`/`.env.local` никогда не коммитить.

## Поднять свой сервер с нуля (свой Vercel + Upstash)

Понадобится бесплатный аккаунт Vercel (план Hobby, личное некоммерческое
использование) и бесплатный Redis с REST API (Upstash). Карта не требуется.

1. **Установить и войти в Vercel CLI** (если ещё не установлен):
   ```bash
   npm install -g vercel@latest        # или npm install -g vercel --prefix ~/.local
   vercel login                        # откроет браузер / device-код
   vercel whoami
   ```
2. **Привязать папку `server/` к своему новому проекту** (имя проекта выберите
   своё, например `my-opencode-limits-sync`; без чужих `--scope`):
   ```bash
   cd server
   vercel link --yes --project my-opencode-limits-sync
   ```
   Если проекта ещё нет, CLI создаст его в вашем аккаунте/команде по умолчанию.
   Можно также сразу деплоить с `vercel deploy --prod --yes --project <имя> --create-if-missing`.
3. **Создать Redis (Upstash) и подключить к проекту** — любым из двух способов:
   - **Через Vercel Marketplace:**
     ```bash
     vercel install upstash/upstash-kv --name my-opencode-limits-kv
     ```
     Если CLI попросит принять условия маркетплейса — откройте ссылку из вывода
     в браузере, подтвердите и повторите команду. Выберите бесплатный план Free.
     Переменные `KV_REST_API_URL` / `KV_REST_API_TOKEN` (и ещё несколько) сами
     добавятся в окружение проекта.
   - **Напрямую на upstash.com:** создайте бесплатную Redis-базу, скопируйте
     `UPSTASH_REDIS_REST_URL` и `UPSTASH_REDIS_REST_TOKEN` и добавьте их в проект:
     ```bash
     vercel env add UPSTASH_REDIS_REST_URL production --value 'https://...' --yes
     vercel env add UPSTASH_REDIS_REST_TOKEN production --value '...' --yes
     ```
4. **Создать токен синка и добавить его в env Vercel:**
   ```bash
   TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
   vercel env add SYNC_TOKEN production --value "$TOKEN" --yes
   ```
   Сохраните этот токен в менеджере паролей — потом введёте его в настройках
   приложения на каждом устройстве. Из Vercel секрет обратно не читается.
5. **Задеплоить:**
   ```bash
   vercel deploy --prod --yes
   ```
   В выводе будет Production URL вида `https://my-opencode-limits-sync.vercel.app`
   (точный адрес смотрите в выводе/дашборде). Если меняли env-переменные после
   деплоя — задеплойте ещё раз, изменения применяются к новым деплоям.
6. **Проверить:**
   ```bash
   curl https://my-opencode-limits-sync.vercel.app/api/health
   # {"ok":true,"service":"opencode-limits-sync"}

   curl -H "Authorization: Bearer $TOKEN" \
        https://my-opencode-limits-sync.vercel.app/api/sync
   # {"devices":{},"serverTime":...}
   ```
7. **Прописать в приложении** (⚙ → Синхронизация) на каждом устройстве:
   - URL синка: `https://my-opencode-limits-sync.vercel.app/api/sync`
   - Токен синка: ваш `SYNC_TOKEN`
   - Имя устройства: своё на каждом устройстве (например, `laptop`, `desktop`)
   - Начало дня: `5 ч`
   - На каждом устройстве генерируется свой `device_id`; не копируйте
     `config.json` целиком между устройствами.

Готово: оба устройства синхронизируются через ваш собственный сервер. Данные
автора проекта (`daylight-opencode-limits-sync.vercel.app`) вашей установкой
не используются.

## Обновление сервера и перенос

- После правок в `server/api/*.js`: `vercel deploy --prod --yes`.
- Папка `.vercel/` (связка с проектом) в `.gitignore`; после свежего клона
  репозитория выполните `vercel link --yes --project <ваше-имя>` ещё раз.
- Все данные — в одном Redis-хеше `oc-limits:devices`; выгрузить их можно
  запросом `GET /api/sync` с токеном. Если Vercel/Upstash изменят условия,
  функцию легко перенести на другой хостинг: она использует только `fetch` и
  `node:crypto`, а хранилище — Upstash REST. В приложении достаточно поменять
  «URL синка» в настройках.
- Нагрузка: 2 устройства с интервалом 10 минут — около 8 600 вызовов функции в
  месяц и ~17 000 команд Redis в месяц (бесплатный тариф Upstash — 500 000
  команд/мес, 256 МБ; хранится ~2 КБ). Лимиты бесплатных тарифов Vercel и
  Upstash могут меняться; без привязанной карты превышение лимита приводит к
  ошибкам/ограничению, а не к автоматическому списанию.
