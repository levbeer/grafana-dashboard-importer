# Інструкція для DevOps

Цей інструмент перевіряє, адаптує та імпортує JSON-дашборди у
Grafana/Webitel. Скрипт не потребує сторонніх Python-пакетів і підходить для
локального запуску та CI/CD.

## Що потрібно

- Python 3.10+;
- мережевий доступ до Grafana/Webitel;
- Grafana service account token із правами Admin;
- директорія з JSON-дашбордами;
- UID цільового datasource та `domain_id`.

## Підготовка конфігурації

Створіть локальні файли:

```bash
cp json/grafana-projects.example.json json/grafana-projects.json
cp json/grafana-token-exports.example.sh json/grafana-token-exports.sh
```

Приклад проєкту:

```json
{
  "$schema": "./grafana-projects.schema.json",
  "dashboards_dir": "../Dashboards",
  "dashboard_glob": "**/*.json",
  "overwrite": true,
  "create_folders": true,
  "folder_from_local_folder": true,
  "tag_from_local_folder": true,
  "timeout_seconds": 60,
  "retries": 2,
  "projects": [
    {
      "name": "WINFIN PE",
      "enabled": true,
      "grafana_url": "https://webitel.winfin.pe/grafana",
      "api_token": "env:WINFIN_PE_GRAFANA_TOKEN",
      "folder": "WINFIN PE",
      "domain_id": 1,
      "datasource_uid": "ffr0b4v9dee4gf",
      "timezone": "America/Lima"
    }
  ]
}
```

Секрет можна передати через змінну середовища:

```bash
export WINFIN_PE_GRAFANA_TOKEN="<TOKEN>"
```

Або через змонтований файл із секретом:

```json
{
  "api_token": "file:/run/secrets/grafana_token"
}
```

Не записуйте реальні токени у JSON, Git або аргументи командного
рядка. Локальні `grafana-projects.json` і `grafana-token-exports.sh` уже
додані до `.gitignore`.

## Рекомендована послідовність запуску

### 1. Перевірити конфіг і дашборди

```bash
./grafana-import --validate
```

Ця команда не звертається до мережі та нічого не змінює.

### 2. Перевірити авторизацію

```bash
./grafana-import --check-auth
```

### 3. Перевірити datasource

```bash
./grafana-import --check-datasources
```

### 4. Переглянути повний план

```bash
./grafana-import --dry-run --summary \
  --report artifacts/grafana-plan.json
```

### 5. Виконати імпорт

```bash
./grafana-import --yes \
  --report artifacts/grafana-import.json
```

У звичайному терміналі скрипт попросить підтвердження. Для CI/CD обов’язково
передайте `--yes`.

### 6. Перевірити результат у Grafana

```bash
./grafana-import --verify-imported
```

Команда перевірить наявність кожного дашборда, його UID та title.

## Корисні команди

Вивести проєкти:

```bash
./grafana-import --list-projects
```

Обробити один проєкт:

```bash
./grafana-import --project "WINFIN PE" --dry-run
```

Обробити одну категорію:

```bash
./grafana-import --dashboard-glob 'Outbound/*.json' --dry-run
```

Передати параметри без редагування конфігурації:

```bash
./grafana-import \
  --project "WINFIN PE" \
  --domain-id 1 \
  --datasource-uid ffr0b4v9dee4gf \
  --variable operation_timezone=America/Lima \
  --timezone America/Lima \
  --tag release:2026-07 \
  --dry-run
```

Експортувати підготовлені JSON для ручного перегляду:

```bash
./grafana-import --dry-run --export-dir prepared-dashboards
```

Продовжувати після окремих помилок:

```bash
./grafana-import --yes --continue-on-error \
  --report artifacts/grafana-import.json
```

За замовчуванням використовується строгий режим: перша помилка зупиняє імпорт.

## Основні параметри конфігурації

| Параметр | Призначення |
| --- | --- |
| `dashboards_dir` | Коренева директорія з дашбордами |
| `dashboard_glob` | Маска файлів для імпорту |
| `exclude_globs` | Маски файлів, які потрібно виключити |
| `grafana_url` | URL Grafana/Webitel |
| `api_token` | Посилання `env:` або `file:` на токен |
| `org_id` | Значення заголовка `X-Grafana-Org-Id` |
| `folder`, `folder_uid` | Цільова коренева папка |
| `create_folders` | Дозволити автоматичне створення папок |
| `folder_from_local_folder` | Відтворити локальну структуру папок |
| `domain_id` | Значення Grafana-змінної `domain_id` |
| `variables` | Інші змінні дашборда |
| `datasource_uid` | Основний PostgreSQL datasource |
| `datasource_uid_map` | Мапінг старих datasource на нові |
| `overwrite` | Оновлювати дашборди з тим самим UID |
| `preserve_uids` | Зберігати UID із початкового JSON |
| `tags` | Додаткові теги |
| `timezone`, `refresh` | Часовий пояс та інтервал оновлення |
| `timeout_seconds` | Таймаут HTTP-запиту |
| `retries` | Кількість повторних запитів |
| `ca_file` | Власний CA bundle |
| `tls_insecure_skip_verify` | Вимкнення перевірки TLS лише для діагностики |
| `message` | Коментар до версії дашборда у Grafana |

Повний перелік CLI-параметрів:

```bash
./grafana-import --help
```

Машиночитаний опис конфігурації:
`json/grafana-projects.schema.json`.

## Безпека

- Використовуйте окремий service account для CI/CD.
- Надавайте лише необхідні права.
- Використовуйте HTTPS із валідним hostname.
- Не використовуйте `tls_insecure_skip_verify` у production.
- Регулярно змінюйте токени та встановлюйте строк їх дії.
- Зберігайте JSON-звіти імпорту як CI artifacts.

Якщо токен хоча б тимчасово потрапив у tracked-файл, його потрібно відкликати
та створити новий перед передачею репозиторію.

## Повторний запуск і відкат

UID дашбордів генеруються детерміновано. Повторний запуск оновлює ті самі
дашборди й не створює дублікати.

Grafana зберігає історію версій змінених дашбордів. Для відкату відкрийте
дашборд у Grafana, перейдіть до історії версій і відновіть потрібну версію.

Імпортер не видаляє дашборди або папки.
