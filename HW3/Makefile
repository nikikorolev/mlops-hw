CONFIG ?= baseline
CONCURRENCY ?= 1
COMPOSE = docker compose
CONTRACT = docker compose -p nimbusdesk-contract -f compose.yaml -f compose.test.yaml

.PHONY: env up seed index health test real-test release-check eval load rebuild-memory package-results down clean

env:
	python3 tools/make_env.py

up:
	CONFIG=$(CONFIG) $(COMPOSE) up --build -d --wait

seed:
	$(COMPOSE) exec -T domain python -m nimbus.seed
	$(MAKE) index

index:
	$(COMPOSE) exec -T agent python -m nimbus.agent.retrieval

rebuild-memory:
	$(COMPOSE) exec -T agent python -m nimbus.agent.memory

health:
	$(COMPOSE) ps
	$(COMPOSE) exec -T agent python -m nimbus.health

test: env
	@set -e; trap '$(CONTRACT) down' EXIT; \
	$(CONTRACT) up --build -d --wait; \
	$(CONTRACT) exec -T domain python -m nimbus.seed; \
	$(CONTRACT) exec -T agent python -m pytest -q --junitxml=results/contracts.xml

release-check: test

real-test:
	REAL_MODEL_TESTS=1 uv run --locked python -m pytest tests/test_real_model.py -q --junitxml=results/real-model-tests.xml

eval:
	$(COMPOSE) exec -T -e AGENT_VARIANT=$(CONFIG) agent python -m nimbus.evaluate --variant $(CONFIG)

load:
	$(COMPOSE) exec -T -e AGENT_VARIANT=$(CONFIG) agent python -m nimbus.load --concurrency $(CONCURRENCY)

package-results:
	python3 tools/package_results.py

down:
	$(COMPOSE) down

clean:
	$(COMPOSE) down -v
	$(CONTRACT) down -v
