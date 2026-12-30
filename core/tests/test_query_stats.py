"""What statements filter on (spec 059): the parser of `pg_stat_statements` texts."""

from __future__ import annotations

import pytest

from sahifa_core.query_stats import Statement, filter_use, filters

TABLES = {
    ("shop", "orders"): frozenset({"id", "customer_id", "note", "status", "day", "Mixed"}),
    ("shop", "customers"): frozenset({"id", "email", "country"}),
    ("crm", "customers"): frozenset({"id", "email"}),
    ("shop", "items"): frozenset({"id", "order_id", "sku"}),
}
ORDERS = ("shop", "orders")


def found(text: str) -> set[tuple[str, str, str]]:
    result = filters(text, TABLES)
    assert result is not None, "the statement should parse"
    return result


@pytest.mark.parametrize(
    ("text", "columns"),
    [
        ("SELECT * FROM shop.orders WHERE customer_id = $1", {"customer_id"}),
        ("SELECT * FROM orders WHERE $1 = customer_id", {"customer_id"}),
        ("SELECT * FROM orders o WHERE o.day >= $1 AND o.day < $2", {"day"}),
        ("SELECT * FROM orders WHERE day BETWEEN $1 AND $2 AND status <= $3", {"day", "status"}),
        ("SELECT * FROM orders WHERE status IN ($1, $2, $3)", {"status"}),
        ("SELECT * FROM orders WHERE (customer_id = $1) AND ((note = $2))", {"customer_id", "note"}),
        ("SELECT * FROM orders WHERE customer_id = 42 AND note = 'a literal'", {"customer_id", "note"}),
        ("SELECT * FROM orders WHERE customer_id = $1::int + 1", {"customer_id"}),
        ("UPDATE shop.orders SET status = $1 WHERE note = $2 AND customer_id > $3", {"note", "customer_id"}),
        ("DELETE FROM shop.orders WHERE day < $1", {"day"}),
        ("SELECT count(*) FROM (SELECT 1 FROM orders WHERE note = $1) s", {"note"}),
        ("WITH recent AS (SELECT * FROM orders WHERE day > $1) SELECT * FROM recent", {"day"}),
        ("SELECT * FROM items WHERE EXISTS (SELECT 1 FROM orders WHERE customer_id = $1)", {"customer_id"}),
        ("SELECT * FROM orders WHERE customer_id = $1 ORDER BY day LIMIT $2", {"customer_id"}),
        (
            "SELECT * FROM orders WHERE customer_id = $1 UNION ALL SELECT * FROM orders WHERE note = $2",
            {"customer_id", "note"},
        ),
        ("INSERT INTO shop.items SELECT * FROM orders WHERE customer_id = $1", {"customer_id"}),
    ],
)
def test_a_filter_is_a_bare_column_compared_with_a_value(text: str, columns: set[str]) -> None:
    assert found(text) == {(*ORDERS, c) for c in columns}


@pytest.mark.parametrize(
    "text",
    [
        "SELECT * FROM orders",
        "SELECT * FROM orders WHERE customer_id = $1 OR note = $2",
        "SELECT * FROM orders WHERE NOT (customer_id = $1)",
        "SELECT * FROM orders WHERE lower(note) = $1",
        "SELECT * FROM orders WHERE note::text = $1",
        "SELECT * FROM orders WHERE note LIKE $1",
        "SELECT * FROM orders WHERE note IS NULL",
        "SELECT * FROM orders WHERE customer_id <> $1",
        "SELECT * FROM orders WHERE customer_id = id",
        "SELECT * FROM orders WHERE customer_id IN (SELECT id FROM crm.people)",
        "SELECT * FROM orders WHERE customer_id = (SELECT max(id) FROM crm.people)",
        "SELECT * FROM orders WHERE customer_id + 1 = $1",
        "SELECT * FROM orders HAVING count(*) > $1",
        # A table outside the scan, a CTE of a scanned table's name, another database.
        "SELECT * FROM warehouse.stock WHERE customer_id = $1",
        "WITH orders AS (SELECT 1 AS customer_id) SELECT * FROM orders WHERE customer_id = $1",
        "SELECT * FROM other.shop.orders WHERE customer_id = $1",
        "SELECT * FROM shop.orders WHERE no_such_column = $1",
        # Not statements that filter anything.
        "SET search_path = shop",
        "BEGIN",
        "COPY shop.orders FROM STDIN",
        "CREATE INDEX ON shop.orders (customer_id)",
    ],
)
def test_statements_that_filter_nothing_here(text: str) -> None:
    assert found(text) == set()


def test_columns_are_placed_by_qualifier_or_by_the_only_table_that_has_them() -> None:
    # `customers` without a schema is two tables of the scan: the statement does not say which.
    assert found("SELECT * FROM customers WHERE email = $1") == set()
    assert found("SELECT * FROM crm.customers WHERE email = $1") == {("crm", "customers", "email")}
    join = "SELECT * FROM orders o JOIN shop.customers c ON c.id = o.customer_id"
    # Qualified columns go to their tables; the join's own condition compares two columns.
    assert found(f"{join} WHERE c.country = $1 AND o.status = $2") == {
        ("shop", "customers", "country"),
        (*ORDERS, "status"),
    }
    # Unqualified: `country` is in one of the two, `id` in both.
    assert found(f"{join} WHERE country = $1") == {("shop", "customers", "country")}
    assert found(f"{join} WHERE id = $1") == set()
    # A value compared inside the ON clause counts like one in WHERE.
    assert found(f"{join} AND c.country = $1") == {("shop", "customers", "country")}
    # A source that is not a table of the scan may own an unqualified column: nothing is taken,
    assert found("SELECT * FROM orders, unnest($1::int[]) AS u(status) WHERE status = $2") == set()
    assert found("SELECT * FROM orders JOIN warehouse.stock s ON true WHERE note = $1") == set()
    # but a qualified one is.
    assert found("SELECT * FROM orders o JOIN warehouse.stock s ON true WHERE o.note = $1") == {
        (*ORDERS, "note")
    }
    # An alias hides the table's name, and a qualifier that is no source places nothing.
    assert found("SELECT * FROM orders o WHERE orders.note = $1") == set()
    # The inner query's tables are its own.
    assert found(
        "SELECT * FROM shop.customers c WHERE c.id IN ($1) AND EXISTS "
        "(SELECT 1 FROM items i WHERE i.order_id = $2 AND sku = $3)"
    ) == {("shop", "customers", "id"), ("shop", "items", "order_id"), ("shop", "items", "sku")}
    assert found("UPDATE orders SET status = $1 FROM shop.customers c WHERE c.email = $2") == {
        ("shop", "customers", "email")
    }


def test_names_are_folded_as_postgres_reads_them() -> None:
    assert found("SELECT * FROM SHOP.Orders WHERE Customer_ID = $1") == {(*ORDERS, "customer_id")}
    assert found('SELECT * FROM "shop"."orders" WHERE "Mixed" = $1') == {(*ORDERS, "Mixed")}
    # Unquoted, `Mixed` is `mixed`, which the table does not have; quoted, `Orders` is no table.
    assert found("SELECT * FROM shop.orders WHERE Mixed = $1") == set()
    assert found('SELECT * FROM shop."Orders" WHERE customer_id = $1') == set()


def test_what_cannot_be_parsed_is_counted_not_raised() -> None:
    assert filters("SELECT FROM WHERE", TABLES) is None
    assert filters("this is not sql at all )(", TABLES) is None
    assert filters("<insufficient privilege>", TABLES) is None
    assert filters("SELECT * FROM orders WHERE note = $1 " + "-- pad" * 5000, TABLES) is None
    assert filters("SELECT " + "(" * 3000 + "1" + ")" * 3000, TABLES) in (None, set())
    statements = [
        Statement("SELECT * FROM orders WHERE note = $1", 10, 5.0),
        Statement("SELECT FROM WHERE", 99, 1.0),
        Statement("", 1, 1.0),
    ]
    use, unread = filter_use(statements, TABLES)
    assert unread == 2 and set(use) == {(*ORDERS, "note")}


def test_calls_and_time_add_up_per_column() -> None:
    statements = [
        Statement("SELECT * FROM orders WHERE note = $1 AND note < $2", 10, 5.0),
        Statement("SELECT * FROM orders WHERE note = $1 AND customer_id = $2", 3, 1.5),
        Statement("SELECT * FROM orders", 1000, 99.0),
    ]
    use, unread = filter_use(statements, TABLES)
    assert unread == 0
    note, customer = use[(*ORDERS, "note")], use[(*ORDERS, "customer_id")]
    # A statement counts once per column, however often it names it.
    assert (note.statements, note.calls, note.total_ms) == (2, 13, 6.5)
    assert (customer.statements, customer.calls, customer.total_ms) == (1, 3, 1.5)
