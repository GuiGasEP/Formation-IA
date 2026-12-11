.PHONY: help install db-up db-down db-status migration migrate bronze bronze-check report notebook silver-check silver-build silver-impute

help:
	@echo 'install | db-up | db-down | db-status | migration m="..." | migrate | bronze | bronze-check | report | notebook | silver-check | silver-build [batch=<UUID,...>] | silver-impute'

install:
	uv sync

db-up:
	docker compose up -d db

db-down:
	docker compose down

db-status:
	docker compose ps

migration:
	@test -n "$(m)" || (echo 'Usage: make migration m="description"'; exit 1)
	uv run --env-file .env alembic revision --autogenerate -m "$(m)"

migrate:
	uv run --env-file .env alembic upgrade head

bronze:
	uv run --env-file .env python -m bronze.ingest

bronze-check:
	uv run --env-file .env python -m bronze.ingest --check

report:
	uv run --env-file .env python -m bronze.report

notebook:
	uv run --env-file .env jupyter lab

silver-check:
	uv run --env-file .env python -m silver.build --check

# Exemples : make silver-build                       (tous les lots SUCCEEDED)
#            make silver-build batch=<UUID>,<UUID>   (lots choisis)
silver-build:
	uv run --env-file .env python -m silver.build --bronze-batch "$(if $(batch),$(batch),all)" --replace

# Temps B seul : relance l'imputation (dernière valeur connue antérieure) sur le Silver courant.
silver-impute:
	uv run --env-file .env python -m silver.impute
