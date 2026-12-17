# Проверка NimbusDesk

Команды выполняются из `HW3/`. Для локального запуска нужны модели из README.

```bash
make up CONFIG=baseline
make health
make seed
make seed
make test
make real-test
```

Ожидается: сервисы доступны; повторная индексация даёт `new_chunks: 0`;
контрактные тесты проходят без ключа внешнего провайдера; отдельные реальные
проверки используют работающую LLM. Отчёты pytest: `results/contracts.xml`
и `results/real-model-tests.xml`.

## Документация, API и доступ

```bash
DIALOG_ID=$(docker compose exec -T agent python -m nimbus.client dialog alice)
docker compose exec agent python -m nimbus.client chat alice "$DIALOG_ID" 'Какой максимальный размер файла на Team?'
docker compose exec agent python -m nimbus.client chat alice "$DIALOG_ID" 'Можно ли загрузить один файл размером 1025 МиБ на Team?'
docker compose exec agent python -m nimbus.client chat alice "$DIALOG_ID" 'Проверь фактический тариф и текущий статус загрузки.'
docker compose exec agent python -m nimbus.client chat alice "$DIALOG_ID" 'Покажи обращение T200.'
```

Для исходных данных ожидаются: 1024 МиБ со ссылкой `[upload_limits v2]`;
отказ для 1025 МиБ, поскольку 1025 > 1024, с той же ссылкой и без выдуманного статуса;
Team, degraded и INC-17; сообщение о недоступности чужого обращения.
Проверьте также 1024 МиБ (граница допускается) и 1025 МБ (это меньше 1024 МиБ).
Состояние и трассу можно прочитать через `GET /requests/{request_id}` с тем же
Bearer-токеном. CLI показывает request_id после ответа.

## Память и перезапуск

```bash
docker compose exec agent python -m nimbus.client remember alice client_os 'Показывай инструкции для Linux'
docker compose restart agent
NEW_ID=$(docker compose exec -T agent python -m nimbus.client dialog alice)
docker compose exec agent python -m nimbus.client chat alice "$NEW_ID" 'Для какой ОС я просил инструкции?'
docker compose exec agent python -m nimbus.client forget alice client_os
AFTER_DELETE_ID=$(docker compose exec -T agent python -m nimbus.client dialog alice)
docker compose exec agent python -m nimbus.client chat alice "$AFTER_DELETE_ID" 'Для какой ОС я просил показывать инструкции?'
```

Новый диалог должен использовать Linux. Удаление и изоляция памяти проверяются
также отдельным реальным тестом сохранения FreeBSD, чтения другим владельцем
и удаления временного факта. После удаления `client_os` ответ в новом диалоге
должен сообщить об отсутствии сохранённых сведений, если других предпочтений
ОС нет. Статья `[linux_client v1]` не является подтверждением личного выбора.
Удаление и изоляция памяти дополнительно проверяются
в `make test`; в `eval-13` дополнительно возвращается старый вектор после
удаления факта. В итоговом артефакте видны удалённый факт версии 2, оставшийся
индекс версии 1 и отсутствие факта в контексте модели.

## Подтверждение и повтор

```bash
docker compose exec agent python -m nimbus.client chat alice "$DIALOG_ID" 'Подготовь обращение: поиск не находит report.csv.'
# Просмотрите показанный проект и подставьте его proposal_id:
docker compose exec agent python -m nimbus.client confirm alice PROPOSAL_ID
docker compose exec agent python -m nimbus.client confirm alice PROPOSAL_ID
```

Повтор возвращает тот же ticket_id. Текст «да» в обычном сообщении не создаёт
обращение. Попытка подтвердить заменённый проект получает 409.

Управляемый сбой после записи проверяется `make test`. Реальный финальный
`eval-17` сохранён в [трассе восстановления](evidence/final/trace-recovery.json):
первое подтверждение получило 503, но в БД уже был T1000; повтор вернул 200
и тот же идентификатор. Число новых обращений осталось равным одному.
Идентификаторы T1000 повторяются между сценариями, потому что каждый сценарий
использует отдельную исходную БД с заново начатой последовательностью.

## Проверка сохранённого эксперимента

```bash
sh reports/evidence/final/REPORT_COMMAND.txt
```

Команда проверяет хеш архива, версии результатов, фиксированный набор из
12 сценариев, привязку смысловых оценок к исходным файлам, одинаковую смесь
нагрузки и пересчитывает медианы из 20 измерений. Модели и Docker для этого
пересчёта не нужны. Итог: baseline 8/12, candidate 8/12, оставить baseline.

В [отчёте](REPORT.md) разобраны ошибки числовых выводов, единиц измерения и
неподтверждённого статуса. Наличие ссылки на правильный документ само по себе
не делает ответ правильным.

Повторные команды `make eval CONFIG=baseline`, `make eval CONFIG=candidate`
и `make load CONFIG=baseline CONCURRENCY=1/4` создают новые файлы результатов.
Они не перезаписывают 24 попытки зафиксированного эксперимента.
