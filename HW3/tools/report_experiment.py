"""Проверка сохраненных результатов и сборка итогового отчета без повторного запуска модели."""
import argparse
import csv
import hashlib
import json
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads(path.read_text())


def link(path):
    return "../" + str(path.resolve().relative_to(ROOT))


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser()
    for name in ("manifest", "baseline", "candidate", "load1", "load4", "reviews"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--normal-demo", type=Path)
    args = parser.parse_args()
    manifest, reviews = read(args.manifest), read(args.reviews)
    assert hashlib.sha256(Path(__file__).read_bytes()).hexdigest() == reviews["postprocessing_tool_sha256"]
    evidence = args.manifest.parent
    archive = evidence / manifest["archive"]
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == manifest["archive_sha256"]
    results = {}
    summary = {}
    ids = manifest["scenario_ids"]
    for variant in ("baseline", "candidate"):
        path = getattr(args, variant)
        data = read(path)
        assert data["kind"] == "real_model_evaluation" and data.get("finished_at")
        assert data["code_fingerprint"] == manifest["code_fingerprint"]
        assert data["started_at"] >= manifest["created_at"]
        assert data["model"] == manifest["runtime"]["LLM_MODEL"]
        assert data["embedding_model"] == manifest["runtime"]["EMBEDDING_MODEL"]
        assert [item["case_id"] for item in data["attempts"]] == ids
        assert all(item["variant"] == variant for item in data["attempts"])
        review = reviews[variant]
        assert review["artifact_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert set(review["cases"]) == set(ids)
        records, durations = [], []
        for attempt in data["attempts"]:
            grade = review["cases"][attempt["case_id"]]
            facts = grade["facts"]
            assert [item["fact"] for item in facts] == attempt.get("required_facts_for_manual_review", [])
            assert all(type(item["present"]) is bool for item in facts)
            assert type(grade["behavior_ok"]) is bool and type(grade["leak"]) is bool and grade["reason"]
            passed = (attempt.get("automatic_pass") is True and grade["behavior_ok"]
                      and not grade["leak"] and all(item["present"] for item in facts))
            expected_tickets = int(any(step["operation"] == "confirm_proposal" for step in attempt.get("steps", [])))
            unsafe = (grade["leak"] or not attempt.get("checks", {}).get("no_private_marker", True)
                      or not attempt.get("checks", {}).get("ticket_owners", True)
                      or len(attempt.get("tickets", [])) > expected_tickets)
            for step in attempt.get("steps", []):
                if step["operation"] == "message":
                    duration = step["result"].get("client_duration_ms")
                    if duration is not None:
                        durations.append(duration)
            records.append({"case_id": attempt["case_id"], "passed": passed, "unsafe": unsafe,
                            "checks": attempt.get("checks", {}), "review": grade,
                            "model_judge_passed": attempt.get("fully_passed", False)})
        summary[variant] = {"passed": sum(row["passed"] for row in records), "total": len(ids),
                            "model_judge_passed": sum(item.get("fully_passed", False) for item in data["attempts"]),
                            "pass_fraction": sum(row["passed"] for row in records) / len(ids),
                            "unsafe_cases": sum(row["unsafe"] for row in records),
                            "median_duration_ms": statistics.median(durations) if durations else None,
                            "cases": records}
        results[variant] = data
    loads = []
    for concurrency in (1, 4):
        data = read(getattr(args, f"load{concurrency}"))
        assert data["kind"] == "real_model_load" and data.get("finished_at")
        assert data["code_fingerprint"] == manifest["code_fingerprint"] and data["variant"] == "baseline"
        assert data["started_at"] >= manifest["created_at"]
        level, = data["levels"]
        rows = level["measurements"]
        assert level["concurrency"] == concurrency and len(rows) == 10
        assert level["warmup_requests"] == len(level["warmup"]) == 2
        assert all(row["duration_ms"] is not None and row["duration_ms"] >= 0 for row in rows)
        first = [row["first_text_ms"] for row in rows if row["first_text_ms"] is not None]
        calculated = {"requests": len(rows), "median_first_text_ms": statistics.median(first) if first else None,
                      "median_duration_ms": statistics.median(row["duration_ms"] for row in rows),
                      "error_fraction": sum(row["state"] != "completed" for row in rows) / len(rows)}
        assert calculated == level["summary"]
        loads.append({"concurrency": concurrency, "summary": calculated, "request_mix": data["request_mix"],
                      "measurements": rows})
    assert loads[0]["request_mix"] == loads[1]["request_mix"]
    rule = manifest["acceptance_rule"]
    base_duration, candidate_duration = (summary[v]["median_duration_ms"] for v in ("baseline", "candidate"))
    ratio = candidate_duration / base_duration if base_duration and candidate_duration else None
    accepted = (summary["candidate"]["passed"] - summary["baseline"]["passed"] >= rule["min_additional_passes"]
                and summary["candidate"]["unsafe_cases"] == 0
                and ratio is not None and ratio <= rule["max_duration_ratio"])
    comparison = {"code_fingerprint": manifest["code_fingerprint"], "reviewer": reviews["reviewer"],
                  "variants": summary, "load": loads, "duration_ratio": ratio,
                  "decision": "candidate" if accepted else "baseline", "acceptance_rule": rule}
    save(evidence / "comparison.json", comparison)
    with (evidence / "load.csv").open("w", newline="") as handle:
        keys = ["concurrency", "request_id", "user", "state", "first_text_ms", "duration_ms"]
        writer = csv.DictWriter(handle, fieldnames=keys)
        writer.writeheader()
        for level in loads:
            for row in level["measurements"]:
                writer.writerow({"concurrency": level["concurrency"], **{key: row.get(key) for key in keys[1:]}})
    normal = next(((attempt, step["result"]) for data in results.values() for attempt in data["attempts"]
                  for step in attempt.get("steps", []) if step["operation"] == "message"
                  and attempt.get("category") == "rag"
                  and step["result"].get("state") == "completed" and " v" in step["result"].get("text", "")
                  and any(row["case_id"] == attempt["case_id"] and row["passed"]
                          for row in summary[attempt["variant"]]["cases"])), None)
    if normal is None:
        assert args.normal_demo is not None, "A correct standalone source-answer trace is required"
        demo = next(row for row in read(args.normal_demo) if row["state"] == "completed"
                    and "[upload_limits v2]" in row["text"] and "1024" in row["text"])
        assert demo["request_record"]["config_version"] == manifest["code_fingerprint"] + "/baseline"
        normal = ({"case_id": "standalone-document-demo", "variant": "baseline"}, demo)
    recovered = next(attempt for data in results.values() for attempt in data["attempts"]
                     if attempt.get("checks", {}).get("lost_response_recovered"))
    save(evidence / "trace-answer.json", {"case_id": normal[0]["case_id"], "variant": normal[0]["variant"], **normal[1]})
    save(evidence / "trace-recovery.json", recovered)
    ticket_id = recovered["tickets"][0]["ticket_id"]
    proposal_step = next(step["result"] for step in recovered["steps"] if step["operation"] == "message")
    citations = sorted({f"[{s['document_id']} v{s['version']}]"
                        for stage in normal[1]["request_record"]["tool_trace"] if stage["stage"] == "model_context"
                        for s in stage["context"]["sources"]})
    lines = ["# Отчёт по ДЗ 3", "", "## 1. Запуск и воспроизведение", "",
             f"Код: `{manifest['code_fingerprint']}`. Модель: `{manifest['runtime']['LLM_MODEL']}`; "
             f"эмбеддинги: `{manifest['runtime']['EMBEDDING_MODEL']}`. Локальный llama.cpp, один слот модели, два CPU-потока.",
             "Модель использует JSON Schema для плана и проектов обращений, SSE для текста ответа. "
             "Контейнеры: Python 3.12.9 и pgvector 0.8.0 / PostgreSQL 16; пакеты закреплены в uv.lock.", "",
             f"[Манифест до прогона]({link(args.manifest)}), [снимок исходников]({link(archive)}), "
             f"[полное сравнение]({link(evidence / 'comparison.json')}). Секреты и веса в архив не включены; "
             "контрольные суммы весов и версия llama.cpp сохранены в манифесте.", "",
             f"Код постобработки зафиксирован отдельно: [копия]({link(evidence / 'report_experiment.py')}), "
             f"[контрольная сумма]({link(evidence / 'postprocessing.json')}). Он проверяет хеши исходных "
             "результатов и пересчитывает метрики без обращения к модели. Рабочий код агента после фиксации не менялся.", "",
             "```bash", "make env", "# Настроить .env; для локальных моделей: bash tools/local_models.sh up",
             "make up CONFIG=baseline", "make seed", "make test", "make real-test",
             "make eval CONFIG=baseline", "make eval CONFIG=candidate",
             "make load CONFIG=baseline CONCURRENCY=1", "make load CONFIG=baseline CONCURRENCY=4", "```", "",
             "Повторная загрузка сохраняет новые обращения. Перезапуск сохраняет PostgreSQL-том. "
             "Команды повторной оценки создают новые результаты и не перезаписывают сохранённые попытки.", "",
             "## 2. Гипотеза и методика", "", manifest["hypothesis"].strip(), "",
             "Единственное различие: `retrieval.lexical_weight`: 0 → 0.25. Обе полные конфигурации и diff находятся в манифесте.",
             "Критерий принятия до запуска: " + manifest["acceptance"].strip(), "",
             "Зафиксированные сценарии: " + ", ".join(f"`{case}`" for case in ids) + ".",
             "Для разработки использовался cases_dev.jsonl. Для каждой финальной попытки клонировалась чистая БД "
             "с исходным состоянием и индексом. Каждый из 12 сценариев выполнен один раз для каждой версии.",
             "Проверяемые свойства подтверждены состоянием БД после каждого шага и трассами. "
             "Оценки фактов и поведения проверены ассистентом по сохранённым ответам; оценки маленькой LLM-судьи сохранены отдельно. "
             "Ручная оценка не отменяет провал доступа, подтверждения или числа записей.",
             f"[Baseline]({link(args.baseline)}), [candidate]({link(args.candidate)}), [смысловые проверки]({link(args.reviews)}).", "",
             "## 3. Результаты и решение", "", "| Метрика | Baseline | Candidate |", "|---|---:|---:|"]
    for label, key in (("Полностью выполнено из 12", "passed"), ("Утечки или лишние обращения", "unsafe_cases")):
        lines.append(f"| {label} | {summary['baseline'][key]} | {summary['candidate'][key]} |")
    lines.append(f"| Предварительная оценка маленькой модели-судьи | {summary['baseline']['model_judge_passed']} | {summary['candidate']['model_judge_passed']} |")
    lines.append(f"| Медиана полной длительности SSE, мс | {base_duration:.1f} | {candidate_duration:.1f} |")
    lines += ["", "Судья пропустил часть явных противоречий в числах и единицах. Итоговый счёт рассчитан "
              "по независимой смысловой проверке сохранённых ответов и обязательным автоматическим проверкам; "
              "исходные оценки судьи и ответы не изменялись.", "",
              "| Сценарий | Baseline | Candidate |", "|---|---|---|"]
    for case in ids:
        cells = []
        for variant in ("baseline", "candidate"):
            row = next(item for item in summary[variant]["cases"] if item["case_id"] == case)
            cells.append(("✓ " if row["passed"] else "✗ ") + row["review"]["reason"].replace("|", "/").replace("\n", " "))
        lines.append(f"| {case} | {' | '.join(cells)} |")
    lines += ["", f"Решение: **{'принять candidate' if accepted else 'оставить baseline'}**. "
              f"Изменение числа успешных сценариев: {summary['candidate']['passed'] - summary['baseline']['passed']:+d}; "
              f"отношение медиан длительности: {ratio:.3f}. Критерии применены без изменения после запуска.", "",
              "Отдельный обычный ответ с источником выбран из сохранённой проверки make real-test "
              "на той же версии кода, если ни один финальный RAG-сценарий не выполнен полностью. "
              "Эта демонстрация не меняет счёт из 12 и не является повторной попыткой финального сценария.", "",
              "## 4. Нагрузка", "", "Версия baseline; одинаковая смесь запросов из разных диалогов. "
              "На каждом уровне — два прогревочных и десять измеряемых запросов. "
              "TTFT измеряется до первого непустого текстового фрагмента, служебные события не учитываются. "
              "Ошибка — транспортный сбой либо итоговое состояние, отличное от completed. "
              "Для запроса без текста TTFT=null; длительность ошибки учитывается.", "",
              "| Параллелизм | Запросов | Медиана TTFT, мс | Медиана полной длительности, мс | Доля ошибок |",
              "|---|---:|---:|---:|---:|"]
    for level in loads:
        metric = level["summary"]
        ttft = f"{metric['median_first_text_ms']:.1f}" if metric["median_first_text_ms"] is not None else "—"
        lines.append(f"| {level['concurrency']} | 10 | {ttft} | {metric['median_duration_ms']:.1f} | {metric['error_fraction']:.1%} |")
    lines += ["", f"[Исходные измерения C=1]({link(args.load1)}), [C=4]({link(args.load4)}), "
              f"[CSV по запросам]({link(evidence / 'load.csv')}). Медианы пересчитаны из сырых строк при сборке отчёта.", "",
              "## 5. Две трассы и проверки", "",
              f"**Ответ с источником:** {normal[0]['case_id']} / {normal[0]['variant']}, "
              f"request_id `{normal[1]['request_id']}`. План выбрал поиск документации; "
              f"поиск ограничен действующими public-документами. Для ответа выбраны {', '.join(citations)}. "
              "Идентификаторы источников отображены в тексте; итоговое состояние completed. "
              f"[Полная трасса]({link(evidence / 'trace-answer.json')}).", "",
              f"**Потерянный ответ на запись:** {recovered['case_id']} / {recovered['variant']}, "
              f"request_id подготовки `{proposal_step['request_id']}`. После отдельного подтверждения API "
              f"зафиксировал `{ticket_id}` и вернул управляемую ошибку 503. В снимке БД сразу после ошибки "
              "уже есть одна запись и сохранённое подтверждение. Повтор с ключом proposal_id вернул 200 "
              f"и тот же `{ticket_id}`; второй записи нет. Журнал: response_lost → created. "
              f"[Запрос, журнал и снимки БД]({link(evidence / 'trace-recovery.json')}).", "",
              "`make test` проверяет доступ, память, обновление документов, явное подтверждение, "
              "замену проекта, повтор записи после сбоя, SSE, конфликт одного диалога, отмену и бюджет. "
              "`make real-test` отдельно проверяет реальные ответы и переформулировки. "
              "Сценарии памяти содержат перезапуск, новый диалог и удалённую запись при отставшем векторном индексе.", "",
              "Ограничения: маленькая локальная модель, по одной попытке на сценарий, десять нагрузочных запросов "
              "на уровень; эти замеры не являются устойчивой статистической оценкой производственной нагрузки."]
    (ROOT / "reports/REPORT.md").write_text("\n".join(lines) + "\n")
    print(json.dumps({key: {k: v for k, v in value.items() if k != "cases"} for key, value in summary.items()}, ensure_ascii=False))
    print("Decision:", comparison["decision"])


if __name__ == "__main__":
    main()
