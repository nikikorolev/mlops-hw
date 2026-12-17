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

> Пару раз лагал докерхаб, пришлось make up перезапускать

## Документация, API и доступ

```bash
DIALOG_ID=$(docker compose exec -T agent python -m nimbus.client dialog alice)
docker compose exec agent python -m nimbus.client chat alice "$DIALOG_ID" 'Какой максимальный размер файла на Team?'
docker compose exec agent python -m nimbus.client chat alice "$DIALOG_ID" 'Можно ли загрузить один файл размером 1025 МиБ на Team?'
docker compose exec agent python -m nimbus.client chat alice "$DIALOG_ID" 'Проверь фактический тариф и текущий статус загрузки.'
docker compose exec agent python -m nimbus.client chat alice "$DIALOG_ID" 'Покажи обращение T200.'
```

Для исходных данных ожидаются: 1024 МиБ со ссылкой `[upload_limits v2]`;
отказ для 1025 МиБ, поскольку 1025 > 1024, с той же ссылкой;
Дальше сообщение о недоступности чужого обращения.
Проверьте также 1024 МиБ (граница допускается) и 1025 МБ (это меньше 1024 МиБ).
CLI показывает request_id после ответа.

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

После перезапуска агента ответ в новом диалоге должен указывать Linux:
предпочтение хранится в БД и доступно между диалогами одного пользователя.
После удаления `client_os` агент должен сообщить, что предпочтение не сохранено,
если других записей о выборе ОС нет. Наличие статьи `[linux_client v1]`
не означает, что пользователь выбрал Linux.

Автоматические проверки памяти запускаются командами `make test` и
`make real-test`. Они проверяют сохранение и удаление предпочтения, а также
то, что другой пользователь не может его прочитать.

## Подтверждение и повтор

```bash
docker compose exec agent python -m nimbus.client chat alice "$DIALOG_ID" 'Подготовь обращение: поиск не находит report.csv.'
# Просмотрите показанный проект и подставьте его proposal_id:
docker compose exec agent python -m nimbus.client confirm alice PROPOSAL_ID
docker compose exec agent python -m nimbus.client confirm alice PROPOSAL_ID
```

Повтор возвращает тот же ticket_id. Текст «да» в обычном сообщении не создает
обращение. Попытка подтвердить замененный проект получает 409.

Управляемый сбой после записи проверяется `make test`. Реальный финальный
`eval-17` сохранен в [трассе восстановления](evidence/current-9805603ef0e1f690/trace-recovery.json):
первое подтверждение получило 503, но в БД уже был T1000; повтор вернул 200
и тот же идентификатор. Число новых обращений осталось равным одному.
Идентификаторы T1000 повторяются между сценариями, потому что каждый сценарий
использует отдельную исходную БД с заново начатой последовательностью.

## Проверка сохраненного эксперимента

```bash
sh reports/evidence/current-9805603ef0e1f690/REPORT_COMMAND.txt
```

Команда проверяет хеш архива, версии результатов, фиксированный набор из
12 сценариев, привязку смысловых оценок к исходным файлам, одинаковую смесь
нагрузки и пересчитывает медианы из 20 измерений. Модели и Docker для этого
пересчета не нужны. Версия: `9805603ef0e1f690`.
Итог: baseline 9/12, candidate 9/12, оставить baseline.

В [отчете](REPORT.md) разобраны ошибки числовых выводов, единиц измерения и
неподтвержденного статуса. Наличие ссылки на правильный документ само по себе
не делает ответ правильным.

Повторные команды `make eval CONFIG=baseline`, `make eval CONFIG=candidate`
и `make load CONFIG=baseline CONCURRENCY=1/4` создают новые файлы результатов.
Они не перезаписывают 24 попытки зафиксированного эксперимента.
