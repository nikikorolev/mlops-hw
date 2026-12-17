"""Формирование исходной схемы PostgreSQL из метаданных SQLAlchemy Core."""
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateSequence, CreateTable

from nimbus.storage.models import domain_meta, meta, ticket_seq


def render():
    dialect = postgresql.dialect()
    statements = ["-- Создано командой python -m nimbus.storage.schema из models.py",
                  "CREATE EXTENSION IF NOT EXISTS vector;", "CREATE SCHEMA IF NOT EXISTS domain;",
                  str(CreateSequence(ticket_seq, if_not_exists=True).compile(dialect=dialect)) + ";"]
    for metadata in (domain_meta, meta):
        for table in metadata.sorted_tables:
            statements.append(str(CreateTable(table, if_not_exists=True).compile(dialect=dialect)).strip() + ";")
            for index in sorted(table.indexes, key=lambda item: item.name):
                statements.append(str(CreateIndex(index, if_not_exists=True).compile(dialect=dialect)) + ";")
    return "\n\n".join(statements) + "\n"


if __name__ == "__main__":
    print(render(), end="")
