# Развёртывание по ТЗ «CRM договор», §16

Конфигурация для VPS: Django/DRF, PostgreSQL, Celery с Redis, закрытый MinIO,
Docker. Frontend Next.js развёртывается из соседнего репозитория CRM-Admin.
Существующий вариант для хостинга без Redis продолжает работать отдельно.

## Подготовка

1. Заполнить `.env` по `deploy/.env.production.example`. Дополнить
   `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`, `S3_BUCKET_NAME=travelhub-media`.
   Для воспроизводимой установки задать `MINIO_IMAGE` с проверенным тегом или digest.
2. Собрать образ с обновлённым `uv.lock`:

   ```bash
   docker compose -f docker-compose.prod.yml -f docker-compose.contract.yml build
   docker compose -f docker-compose.prod.yml -f docker-compose.contract.yml config --quiet
   ```

3. Создать резервную копию PostgreSQL и существующего каталога
   `.runtime/media`. Копии хранятся отдельно от сервера, в шифрованном виде.
4. Перевести CRM в режим обслуживания: остановить старые `web`, `jobs`,
   `scheduler`, чтобы новые документы не появились во время копирования.

## Перенос и запуск

```bash
docker compose -f docker-compose.prod.yml stop web jobs scheduler
docker compose -f docker-compose.prod.yml -f docker-compose.contract.yml up -d db redis minio
docker compose -f docker-compose.prod.yml -f docker-compose.contract.yml run --rm object-storage-init
docker compose -f docker-compose.prod.yml -f docker-compose.contract.yml run --rm web python manage.py migrate --noinput
docker compose -f docker-compose.prod.yml -f docker-compose.contract.yml run --rm web python manage.py copy_media_to_s3 --source /app/media
docker compose -f docker-compose.prod.yml -f docker-compose.contract.yml run --rm web python manage.py copy_media_to_s3 --source /app/media --apply
docker compose -f docker-compose.prod.yml -f docker-compose.contract.yml run --rm web python manage.py copy_media_to_s3 --source /app/media
docker compose -f docker-compose.prod.yml -f docker-compose.contract.yml run --rm web python manage.py collectstatic --noinput
docker compose -f docker-compose.prod.yml -f docker-compose.contract.yml up -d web jobs scheduler
```

Последняя проверка копирования должна показывать `pending=0`, без конфликтов
контрольных сумм. Команда сохраняет пути файлов из базы, не перезаписывает
объекты с отличающимся содержимым и не удаляет исходные файлы.

MinIO и Redis доступны только во внутренней Docker-сети. MinIO не получает
анонимную политику доступа. Скачивание документов проходит через защищённый
API CRM, включая проверку организации и конфиденциальности.

## Проверка после запуска

- Вход, список заказов, создание задачи и её выполнение.
- Создание и скачивание документа, открытие старой версии до переноса.
- Импорт квитанции: постановка задания, выполнение, результат в API `/jobs/`.
- Логи `jobs`: Celery выполняет `common.consume_background_jobs`.
- Логи `scheduler`: Beat отправляет проверки каждую минуту.
- Календарь: день, неделя, месяц; сроки задач, услуг и КП.
- `GET /health/live/` и `GET /health/ready/`.

PostgreSQL остаётся постоянным реестром бизнес-заданий: в нём хранятся
прогресс, повторы, отмена и результат. Celery/Redis исполняют потребителя этой
очереди и периодические проверки. Старый постоянный `run_jobs` одновременно
с Celery запускать не следует. Сбой Redis не удаляет записи заданий.

## Резервное копирование

`deploy/backup.sh` создаёт только дамп PostgreSQL. После перехода на MinIO
резервировать нужно также **все объекты bucket** и конфигурацию, включая ключ
шифрования полей. Для объектов использовать S3-совместимое резервирование
с отдельными реквизитами и историей версий; зеркало с удалением не заменяет
резервную копию. Не включать секреты в Git.

Ежедневное задание резервирования и тест восстановления на отдельной БД и
bucket настраиваются на инфраструктуре заказчика. Их фактическое выполнение
не подтверждается локальными unit-тестами.

До первого нового документа в MinIO возможен возврат к локальному варианту
Compose с сохранённой копией `.runtime/media`. После появления новых файлов
сначала требуется обратное копирование и проверка объектов; простое
отключение S3 сделает новые файлы недоступными.

## Уточнения заказчика от 02.12.2026

- Перед развёртыванием применить `accounts.0013`, `common.0005` и `common.0006` (обычный `migrate`). Миграция переносит личные фильтры, оставляя исходные настройки, и добавляет системным администраторам права общих фильтров. Пользовательские роли не сбрасываются.
- Общие фильтры управляются `filters.manage_department` и `filters.manage_organization`; `settings.manage` разрешает управление всеми общими фильтрами своего tenant. Обычный пользователь применяет общие наборы, не изменяя их.
- Граница «отдел» — согласованное подразделение оргструктуры. Допуск на организацию/отдел назначается через Настройки → Параметры системы → Область доступа к заказам. Права на действия и услуги проверяются отдельно.
- Уведомления: SMTP и Telegram используют существующие реквизиты. Для прямых текстовых уведомлений MAX задать `MAX_BOT_TOKEN`, при необходимости `MAX_BOT_API_URL` (по умолчанию `https://platform-api2.max.ru`); в профиле указать числовой ID пользователя, `user_id:<ID>` или `chat_id:<ID>`. Пользователь должен разрешить общение с ботом. Для файлов MAX сохраняется существующий HTTP-шлюз `MAX_API_URL`/`MAX_API_TOKEN`.
- Прямой адаптер MAX использует `POST /messages`, идентификатор в query и необёрнутый токен в `Authorization`. Источник: [официальная документация MAX](https://dev.max.ru/docs-api/methods/POST/messages), проверена 02.12.2026. TLS-проверка не отключается; доверенные сертификаты на хосте настраивает администратор.
- Выбор канала по типу события имеет приоритет над общим переключателем. CRM остаётся обязательным каналом для созданного уведомления. Без реквизитов канала или получателя внешняя доставка не заявляется успешной. После настройки — проба на согласованных тестовых получателях, с проверкой очереди доставок.
- Резервные копии пока согласуются: [предложение](BACKUP_PROPOSAL_2026-12-02.md). Рабочее расписание этим изменением не включается.
- Существующие поставщики остаются текущим объёмом приёмки. Для новых поставщиков нужны отдельные подключения; фиктивные услуги и учётные данные не добавляются.

## Celery/Redis без переноса файлов

`docker-compose.celery.yml` переводит jobs/scheduler на Celery и Redis, сохраняя текущее media-хранилище. Не применять его одновременно с полным `docker-compose.contract.yml`.

```bash
docker compose -f docker-compose.prod.yml -f docker-compose.celery.yml config -q
docker compose -f docker-compose.prod.yml -f docker-compose.celery.yml up -d redis
# После резервной копии и завершения активных jobs:
docker compose -f docker-compose.prod.yml stop jobs scheduler
docker compose -f docker-compose.prod.yml -f docker-compose.celery.yml up -d web jobs scheduler
docker compose -f docker-compose.prod.yml -f docker-compose.celery.yml exec -T web python manage.py check_celery_worker --timeout 30
```

Успешный probe доказывает доставку через брокер и исполнение отдельным worker-ом через общий cache. Он не создаёт заказов, сообщений или обращений к поставщикам. PostgreSQL остаётся постоянным реестром бизнес-заданий; Celery исполняет потребителя этого реестра. После успешного переключения записать `docker-compose.celery.yml` в `.runtime/deployment-overlay`: `deploy/deploy.sh` и `deploy/snapshot.sh` сохраняют выбранную конфигурацию следующих запусков. Закрепить проверенный `REDIS_IMAGE` digest в серверном `.env`.

## Полная копия и проверка восстановления

`deploy/snapshot.sh` создаёт новый комплект БД, media и манифестов без ротации и без установки cron. Перед запуском остановить web/jobs/scheduler и дождаться завершения активных заданий. Скрипт отказывается работать при запущенных пишущих сервисах.

```bash
# Запуск от администратора хоста; db остаётся включён.
./deploy/snapshot.sh
python3 deploy/verify_backup.py /полный/путь/к/комплекту
```

Экспорт media использует Django Storage API, подходит для локального и настроенного S3-хранилища. Манифест содержит SHA-256 каждого файла; offline-проверка сверяет архив и дамп, отвергает отсутствующие объекты, повреждения, ссылки и выходящие из каталога пути. Исходники не удаляются. Манифесты и копии содержат частные данные, их не публикуют в Git. Ключи шифрования и конфигурацию сохраняют отдельно в защищённом хранилище. Проверка checksum не заменяет настоящий restore в отдельную БД и каталог. Расписание, ротация и внешнее хранилище остаются на согласовании.

## MinIO: требуется решение по дистрибутиву

Проверка 03.12.2026: официальный репозиторий [minio/minio](https://github.com/minio/minio) архивирован владельцем; образ `quay.io/minio/minio:RELEASE.2025-09-07T16-13-09Z` не удалось получить через manifest inspect на доступном сервере. Причина недоступности registry сама по себе не доказывает удаление образа.

`MINIO_IMAGE` в полном overlay теперь обязателен: не используем плавающий `latest`. До переноса рабочих файлов нужно согласовать источник поддерживаемого/проверенного образа MinIO либо письменно согласовать другое S3-совместимое хранилище. Возможность Storage API и экспорт файлов проверяются отдельно; успешный InMemoryStorage-тест не означает живую проверку MinIO. До этого решения рабочие файлы остаются на текущем защищённом диске.
