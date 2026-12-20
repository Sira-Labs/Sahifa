"""Column lineage from view SQL, dbt models and OpenLineage; following it upstream (spec 044)."""

from __future__ import annotations

import time

import pytest

from sahifa_core.lineage import (
    AssetLineage,
    ColumnRef,
    LineageEdge,
    LineageError,
    openlineage_datasets,
    openlineage_edges,
    parse_dbt,
    parse_view,
    upstream_of,
)
from sahifa_core.models import AssetRef

VIEW = AssetRef(namespace="public", name="v_orders", kind="view")


def col(namespace: str, asset: str, column: str) -> ColumnRef:
    return ColumnRef(namespace=namespace, asset=asset, column=column)


def pairs(result: AssetLineage) -> set[str]:
    """Edges as ``downstream<-upstream`` label pairs."""
    return {(f"{e.downstream.label}<-{e.upstream.label}") for e in result.edges}


def edge_of(result: AssetLineage, downstream: str, upstream: str) -> LineageEdge:
    return next(e for e in result.edges if e.downstream.label == downstream and e.upstream.label == upstream)


def test_a_columns_label_quotes_a_dotted_column_name() -> None:
    a, b = ColumnRef(asset="a", column="b.c"), ColumnRef(namespace="a", asset="b", column="c")
    assert a.label == 'a."b.c"' and b.label == "a.b.c" and a.label != b.label
    assert ColumnRef(namespace="public", asset="orders", column="id").label == "public.orders.id"
    assert ColumnRef(asset="orders", column='say "hi"').label == 'orders."say ""hi"""'


def test_projection_aliases_and_expressions() -> None:
    sql = """CREATE VIEW public.v_orders AS
        SELECT o.id AS order_id,
               lower(c.email) AS email,
               CAST(o.total AS DOUBLE PRECISION) AS total,
               o.customer_id
        FROM public.orders o JOIN public.customers c ON c.id = o.customer_id"""
    result = parse_view(VIEW, sql, dialect="postgres")
    assert pairs(result) == {
        "public.v_orders.order_id<-public.orders.id",
        "public.v_orders.email<-public.customers.email",
        "public.v_orders.total<-public.orders.total",
        "public.v_orders.customer_id<-public.orders.customer_id",
    }
    assert edge_of(result, "public.v_orders.email", "public.customers.email").expression == "LOWER(c.email)"
    total = edge_of(result, "public.v_orders.total", "public.orders.total").expression
    assert total is not None and total.startswith("CAST(")
    assert edge_of(result, "public.v_orders.order_id", "public.orders.id").expression is None
    assert [r.label for r in result.references] == ["public.customers", "public.orders"]
    assert result.error is None and result.source == "view"


def test_coalesce_reads_every_column() -> None:
    result = parse_view(AssetRef(name="v"), "SELECT COALESCE(a, b, 'x') AS c FROM t", dialect="postgres")
    assert pairs(result) == {"v.c<-t.a", "v.c<-t.b"}


def test_scalar_subquery_reads_its_own_tables_not_the_outer_ones() -> None:
    known = {"public.orders": ["id", "amount"], "public.payments": ["id", "order_id", "amount"]}
    result = parse_view(
        VIEW,
        "SELECT id, (SELECT max(amount) FROM public.payments) AS paid FROM public.orders",
        dialect="postgres",
        known=known,
    )
    assert pairs(result) == {
        "public.v_orders.id<-public.orders.id",
        "public.v_orders.paid<-public.payments.amount",
    }


def test_correlated_scalar_subquery_reads_its_own_table() -> None:
    known = {"public.orders": ["id", "amount"], "public.payments": ["id", "order_id", "amount"]}
    result = parse_view(
        VIEW,
        "SELECT o.id, (SELECT max(amount) FROM public.payments p WHERE p.order_id = o.id) AS paid"
        " FROM public.orders o",
        dialect="postgres",
        known=known,
    )
    assert pairs(result) == {
        "public.v_orders.id<-public.orders.id",
        "public.v_orders.paid<-public.payments.amount",
    }


def test_scalar_subquery_without_a_from_reads_the_outer_column() -> None:
    known = {"public.orders": ["id", "amount"]}
    result = parse_view(
        VIEW,
        "SELECT o.id, (SELECT o.amount) AS copied FROM public.orders o",
        dialect="postgres",
        known=known,
    )
    assert pairs(result) == {
        "public.v_orders.id<-public.orders.id",
        "public.v_orders.copied<-public.orders.amount",
    }


def test_table_function_in_from_adds_no_source() -> None:
    assert pairs(parse_view(VIEW, "SELECT g FROM generate_series(1, 3) g", dialect="postgres")) == set()
    assert pairs(parse_view(VIEW, "SELECT a FROM read_csv('x.csv')", dialect="duckdb")) == set()


def test_self_reference_is_dropped_regardless_of_case() -> None:
    result = parse_view(AssetRef(namespace="public", name="v"), "SELECT id FROM PUBLIC.V", dialect="postgres")
    assert pairs(result) == set()


def test_star_expands_known_columns() -> None:
    known = {"public.orders": ["id", "total"]}
    result = parse_view(VIEW, "SELECT * FROM orders", dialect="postgres", known=known)
    assert pairs(result) == {
        "public.v_orders.id<-public.orders.id",
        "public.v_orders.total<-public.orders.total",
    }


def test_alias_star_expands_only_that_source() -> None:
    known = {"public.orders": ["id", "total"], "public.customers": ["email"]}
    result = parse_view(
        VIEW,
        "SELECT o.* FROM public.orders o JOIN public.customers c ON c.id = o.id",
        dialect="postgres",
        known=known,
    )
    assert pairs(result) == {
        "public.v_orders.id<-public.orders.id",
        "public.v_orders.total<-public.orders.total",
    }


def test_star_unknown_table_is_a_wildcard() -> None:
    result = parse_view(VIEW, "SELECT * FROM public.orders", dialect="postgres")
    assert pairs(result) == {"public.v_orders.*<-public.orders.*"}
    assert result.edges[0].upstream.column == "*"


def test_star_unknown_table_over_a_known_view_column() -> None:
    """The view's catalog names the column; the unknown upstream stays `*`."""
    result = parse_view(
        AssetRef(name="v", kind="view"), "SELECT * FROM public.orders", dialect="postgres", columns=["id"]
    )
    assert pairs(result) == {"v.id<-public.orders.*"}


def test_cte_and_subquery() -> None:
    sql = """WITH recent AS (SELECT id, email AS mail FROM public.customers WHERE active),
        c2 AS (SELECT r.id, upper(r.mail) AS email_upper FROM recent r)
        SELECT s.id, s.email_upper FROM c2 s"""
    result = parse_view(VIEW, sql, dialect="postgres")
    assert pairs(result) == {
        "public.v_orders.id<-public.customers.id",
        "public.v_orders.email_upper<-public.customers.email",
    }
    # The `upper` is computed inside the CTE: the view copies the CTE's column unchanged.
    assert edge_of(result, "public.v_orders.email_upper", "public.customers.email").expression is None

    sub = parse_view(VIEW, "SELECT x.id FROM (SELECT id FROM public.customers) x", dialect="postgres")
    assert pairs(sub) == {"public.v_orders.id<-public.customers.id"}


def test_union_by_position() -> None:
    sql = "SELECT a AS x, b AS y FROM public.t1 UNION ALL SELECT c, d FROM public.t2"
    result = parse_view(VIEW, sql, dialect="postgres")
    assert pairs(result) == {
        "public.v_orders.x<-public.t1.a",
        "public.v_orders.x<-public.t2.c",
        "public.v_orders.y<-public.t1.b",
        "public.v_orders.y<-public.t2.d",
    }


def test_union_keeps_each_branch_expression() -> None:
    sql = "SELECT a AS x FROM public.t1 UNION ALL SELECT lower(b) FROM public.t2"
    result = parse_view(VIEW, sql, dialect="postgres")
    assert edge_of(result, "public.v_orders.x", "public.t1.a").expression is None
    assert edge_of(result, "public.v_orders.x", "public.t2.b").expression == "LOWER(b)"


def test_union_with_a_branch_of_unknown_width() -> None:
    """`SELECT *` over a table the scan does not know applies to every column of the UNION."""
    known = {"public.known_t": ["a", "b"]}
    sql = "SELECT a, b FROM public.known_t UNION ALL SELECT * FROM public.unknown_t"
    result = parse_view(VIEW, sql, dialect="postgres", columns=["a", "b"], known=known)
    assert pairs(result) == {
        "public.v_orders.a<-public.known_t.a",
        "public.v_orders.a<-public.unknown_t.*",
        "public.v_orders.b<-public.known_t.b",
        "public.v_orders.b<-public.unknown_t.*",
    }


def test_cte_and_subquery_column_lists_rename_outputs() -> None:
    cte = parse_view(
        VIEW,
        "WITH x(y) AS (SELECT id FROM public.orders) SELECT x.y AS order_id FROM x",
        dialect="postgres",
    )
    assert pairs(cte) == {"public.v_orders.order_id<-public.orders.id"}
    sub = parse_view(
        VIEW,
        "SELECT s.y AS order_id FROM (SELECT id FROM public.orders) AS s(y)",
        dialect="postgres",
    )
    assert pairs(sub) == {"public.v_orders.order_id<-public.orders.id"}


def test_cte_named_like_the_table_it_reads() -> None:
    """`WITH orders AS (SELECT id FROM public.orders)` reads the real table, not itself."""
    result = parse_view(
        AssetRef(namespace="public", name="v", kind="view"),
        "WITH orders AS (SELECT id FROM public.orders) SELECT id FROM orders",
        dialect="postgres",
    )
    assert pairs(result) == {"public.v.id<-public.orders.id"}


def test_view_columns_are_named_by_position() -> None:
    """An unaliased expression takes the view's column name, which only the catalog knows."""
    result = parse_view(
        AssetRef(name="v"),
        "SELECT lower(email), total FROM t",
        dialect="postgres",
        columns=["email_clean", "sum_total"],
    )
    assert pairs(result) == {"v.email_clean<-t.email", "v.sum_total<-t.total"}
    assert edge_of(result, "v.email_clean", "t.email").expression == "LOWER(email)"


def test_unqualified_table_takes_the_view_namespace_when_known() -> None:
    view = AssetRef(namespace="analytics", name="v", kind="view")
    known = {"analytics.orders": ["id"], "": []}
    result = parse_view(view, "SELECT id FROM orders", dialect="postgres", known=known)
    assert pairs(result) == {"analytics.v.id<-analytics.orders.id"}

    # An unknown table is the empty namespace, not the view's schema.
    unknown = parse_view(view, "SELECT id FROM orders", dialect="postgres")
    assert pairs(unknown) == {"analytics.v.id<-orders.id"}
    nowhere = parse_view(
        AssetRef(namespace="", name="v", kind="view"), "SELECT id FROM orders", dialect="postgres"
    )
    assert pairs(nowhere) == {"v.id<-orders.id"}


def test_explicit_duckdb_main_is_the_empty_namespace() -> None:
    """`main.orders` stays the empty namespace even when the view's schema has an `orders`."""
    view = AssetRef(namespace="analytics", name="v", kind="view")
    known = {"analytics.orders": ["id"]}
    result = parse_view(view, "SELECT id FROM main.orders", dialect="duckdb", known=known)
    assert pairs(result) == {"analytics.v.id<-orders.id"}


def test_qualified_column_resolves_by_the_visible_alias() -> None:
    """`public.orders o JOIN public.backup orders`: `orders.id` is the backup table."""
    result = parse_view(
        VIEW,
        "SELECT orders.id AS backup_id FROM public.orders o JOIN public.backup orders ON o.id = orders.id",
        dialect="postgres",
    )
    assert pairs(result) == {"public.v_orders.backup_id<-public.backup.id"}


def test_unqualified_column_among_joins() -> None:
    """Known columns decide which table a bare column belongs to."""
    known = {"public.orders": ["id", "customer_id"], "public.customers": ["id", "email"]}
    result = parse_view(
        VIEW,
        "SELECT id AS order_id, email FROM public.orders o JOIN public.customers c ON c.id = o.customer_id",
        dialect="postgres",
        known=known,
    )
    # `id` is in both: the first source that has it wins; `email` only the customers have.
    assert ("public.v_orders.order_id<-public.orders.id") in pairs(result)
    assert ("public.v_orders.email<-public.customers.email") in pairs(result)


def test_duckdb_rewrites_joins_as_a_parenthesised_group() -> None:
    sql = (
        "CREATE VIEW v_orders AS SELECT o.id AS order_id, lower(c.email) AS email "
        "FROM (orders AS o INNER JOIN customers AS c ON ((c.id = o.customer_id)))"
    )
    result = parse_view(AssetRef(name="v_orders", kind="view"), sql, dialect="duckdb")
    assert pairs(result) == {"v_orders.order_id<-orders.id", "v_orders.email<-customers.email"}


def test_recursive_self_reference_is_dropped() -> None:
    sql = "WITH RECURSIVE r AS (SELECT id FROM t UNION ALL SELECT id FROM r) SELECT id FROM r"
    result = parse_view(AssetRef(name="v"), sql, dialect="postgres")
    assert pairs(result) == {"v.id<-t.id"}


def test_bad_sql_is_a_lineage_error() -> None:
    with pytest.raises(LineageError):
        parse_view(VIEW, "SELECT FROM WHERE (", dialect="postgres")
    with pytest.raises(LineageError):
        parse_view(VIEW, "CREATE TABLE t (a int)", dialect="postgres")


def test_dbt_ref_source_config() -> None:
    sql = """{{ config(materialized='view') }}
        {# a comment #}
        select o.id as order_id, c.email
        from {{ source('raw', 'orders') }} o
        join {{ ref('customers') }} c on c.id = o.customer_id
        {% if is_incremental() %}
        where o.updated_at > (select max(updated_at) from {{ this }})
        {% endif %}"""
    result = parse_dbt("m_orders", sql, namespace="mart", dialect="postgres")
    assert result.source == "dbt"
    assert result.asset == AssetRef(namespace="mart", name="m_orders")
    assert pairs(result) == {
        "mart.m_orders.order_id<-raw.orders.id",
        "mart.m_orders.email<-mart.customers.email",
    }
    # `ref` reads another model of the project, in the model's own namespace.
    assert [r.label for r in result.references] == ["mart.customers", "raw.orders"]


def test_dbt_package_ref_takes_the_model_name() -> None:
    result = parse_dbt("m", "select x from {{ ref('pkg', 'customers') }}", dialect="postgres")
    assert pairs(result) == {"m.x<-customers.x"}


def test_dbt_unknown_jinja_is_an_error() -> None:
    with pytest.raises(LineageError, match="Jinja"):
        parse_dbt("m", "select {{ var('start') }} as x from t", dialect="postgres")
    with pytest.raises(LineageError):
        parse_dbt("m", "select x from {{ ref() }}", dialect="postgres")


def test_dbt_dynamic_arguments_are_an_error() -> None:
    """`ref(var('x'))` is not a model name: the string inside the call is not used as one."""
    with pytest.raises(LineageError):
        parse_dbt("m", "select x from {{ ref(var('target_model')) }}", dialect="postgres")
    with pytest.raises(LineageError):
        parse_dbt("m", "select x from {{ source('raw', var('target_table')) }}", dialect="postgres")


def test_dbt_this_is_the_model_in_its_namespace() -> None:
    result = parse_dbt("m", "select a from {{ this }}", namespace="mart", dialect="postgres")
    assert pairs(result) == set()
    assert result.references == []


def test_dbt_whitespace_control_is_accepted() -> None:
    result = parse_dbt("m", "select x from {{- ref('t') -}}", dialect="postgres")
    assert pairs(result) == {"m.x<-t.x"}


def test_dbt_branching_blocks_are_an_error() -> None:
    """`if/else` would keep both branches in the SQL, `for` its body: neither is an edge."""
    with pytest.raises(LineageError, match="Jinja block"):
        parse_dbt("m", "select {% if var('x') %} a {% else %} b {% endif %} from t", dialect="postgres")
    with pytest.raises(LineageError, match="Jinja block"):
        parse_dbt(
            "m", "select a from t {% for c in cols %} join {{ ref(c) }} {% endfor %}", dialect="postgres"
        )


def test_dbt_unterminated_jinja_fails_fast() -> None:
    """An opener without its closer is an error at once, in linear time (spec 044 behaviour 4)."""
    for opener in ("{{", "{%", "{#"):
        start = time.monotonic()
        with pytest.raises(LineageError):
            parse_dbt("m", opener * 50_000, dialect="postgres")
        assert time.monotonic() - start < 1.0


def test_deeply_nested_sql_is_a_lineage_error_not_a_crash() -> None:
    sql = " UNION ALL ".join(["SELECT 1 AS a"] * 1_000)
    with pytest.raises(LineageError):
        parse_view(VIEW, sql, dialect="postgres")


def run_event(**fields: object) -> dict[str, object]:
    return {"eventType": "COMPLETE", "inputs": [], "outputs": [], **fields}


def column_lineage(fields: dict[str, object]) -> dict[str, object]:
    return {
        "namespace": "postgres://shop:5432",
        "name": "shopdb.public.v_orders",
        "facets": {"columnLineage": {"_producer": "x", "fields": fields}},
    }


def test_openlineage_run_event() -> None:
    dataset = column_lineage(
        {
            "email": {
                "inputFields": [
                    {"namespace": "postgres://shop:5432", "name": "shopdb.public.customers", "field": "email"}
                ],
                "transformationDescription": "LOWER",
            },
            "order_id": {
                "inputFields": [
                    {"namespace": "postgres://shop:5432", "name": "shopdb.public.orders", "field": "id"}
                ]
            },
        }
    )
    edges = openlineage_edges(run_event(outputs=[dataset]))
    assert {(e.downstream.label, e.upstream.label) for e in edges} == {
        ("public.v_orders.email", "public.customers.email"),
        ("public.v_orders.order_id", "public.orders.id"),
    }
    assert all(e.source == "openlineage" for e in edges)
    assert edges[0].expression in ("LOWER", None)
    assert next(e for e in edges if e.downstream.column == "email").expression == "LOWER"
    # A list of events is accepted too.
    assert len(openlineage_edges([run_event(outputs=[dataset])])) == 2


def test_openlineage_missing_facets_is_empty() -> None:
    plain = {"namespace": "postgres://shop:5432", "name": "shopdb.public.v_orders"}
    assert openlineage_edges(run_event(outputs=[plain])) == []
    assert openlineage_edges({"eventType": "START"}) == []
    # Only a dataset carrying the facet is an import target: one with empty fields clears its
    # earlier edges; one without the facet changes nothing.
    empty_fields = column_lineage({})
    assert openlineage_datasets(run_event(outputs=[plain, empty_fields])) == [("public", "v_orders")]


def test_openlineage_malformed_event_is_an_error() -> None:
    with pytest.raises(LineageError):
        openlineage_edges({"outputs": "not a list"})
    with pytest.raises(LineageError):
        openlineage_edges({"outputs": None})
    with pytest.raises(LineageError):
        openlineage_edges("not an event")  # type: ignore[arg-type]
    # A dataset without the facet is ignored, with or without a name.
    assert openlineage_edges({"outputs": [{"namespace": "x"}]}) == []
    with pytest.raises(LineageError):
        openlineage_edges({"outputs": [{"facets": {"columnLineage": {"fields": {}}}}]})
    with pytest.raises(LineageError):
        openlineage_edges({"outputs": [{"name": "a.b", "facets": {"columnLineage": {"fields": []}}}]})


def test_upstream_of_chain_and_roots() -> None:
    edges = [
        LineageEdge(
            upstream=col("public", "v_customers", "mail"), downstream=col("public", "v_orders", "email")
        ),
        LineageEdge(
            upstream=col("public", "customers", "email"), downstream=col("public", "v_customers", "mail")
        ),
    ]
    ups = upstream_of([col("public", "v_orders", "email")], edges)
    assert [(u.column.label, u.depth, u.root) for u in ups] == [
        ("public.customers.email", 2, True),
        ("public.v_customers.mail", 1, False),
    ]
    assert ups[0].path == ["public.v_orders.email", "public.v_customers.mail", "public.customers.email"]
    # A column without edges has nothing upstream.
    assert upstream_of([col("public", "orders", "total")], edges) == []


def test_view_over_view_chain_marks_only_the_base_as_root() -> None:
    """Two views: the whole chain, and only the base column is a root."""
    inner = parse_view(
        AssetRef(namespace="public", name="v_customers", kind="view"),
        "SELECT email AS mail FROM public.customers",
        dialect="postgres",
    )
    outer = parse_view(
        AssetRef(namespace="public", name="v_orders", kind="view"),
        "SELECT c.mail AS email FROM public.v_customers c",
        dialect="postgres",
    )
    ups = upstream_of([col("public", "v_orders", "email")], [*inner.edges, *outer.edges])
    assert [(u.column.label, u.depth, u.root) for u in ups] == [
        ("public.customers.email", 2, True),
        ("public.v_customers.mail", 1, False),
    ]
    assert ups[0].path == ["public.v_orders.email", "public.v_customers.mail", "public.customers.email"]


def test_upstream_of_wildcard_edge() -> None:
    edges = [LineageEdge(upstream=col("public", "orders", "*"), downstream=col("public", "v_orders", "*"))]
    assert upstream_of([col("public", "v_orders", "*")], edges)[0].column.label == "public.orders.*"
    # The wildcard downstream stands for every column of the view.
    found = upstream_of([col("public", "v_orders", "total")], edges)
    assert [u.column.label for u in found] == ["public.orders.*"]


def test_upstream_of_cycle_and_hop_limit() -> None:
    cycle = [
        LineageEdge(upstream=col("", "b", "y"), downstream=col("", "a", "x")),
        LineageEdge(upstream=col("", "a", "x"), downstream=col("", "b", "y")),
    ]
    ups = upstream_of([col("", "a", "x")], cycle)
    # `b.y` has an upstream edge (to `a.x`), so it is not a root; the cycle ends the walk.
    assert [(u.column.label, u.depth, u.root) for u in ups] == [("b.y", 1, False)]

    chain = [
        LineageEdge(upstream=col("", f"t{i}", "c"), downstream=col("", f"t{i - 1}", "c"))
        for i in range(1, 12)
    ]
    short = upstream_of([col("", "t0", "c")], chain, max_hops=3)
    assert [u.column.asset for u in short] == ["t3", "t2", "t1"]
    assert [u.root for u in short] == [False, False, False]


def test_root_does_not_depend_on_edge_order() -> None:
    """A column reachable through another is not a root, whichever edge is seen first."""
    base = [
        LineageEdge(upstream=col("", "B", "x"), downstream=col("", "S", "x")),
        LineageEdge(upstream=col("", "A", "x"), downstream=col("", "S", "x")),
        LineageEdge(upstream=col("", "B", "x"), downstream=col("", "A", "x")),
    ]
    for order in ([0, 1, 2], [1, 0, 2]):
        roots = {u.column.asset: u.root for u in upstream_of([col("", "S", "x")], [base[i] for i in order])}
        assert roots == {"A": False, "B": True}


def test_upstream_of_diamond_lists_a_column_once() -> None:
    edges = [
        LineageEdge(upstream=col("", "a", "x"), downstream=col("", "v", "c")),
        LineageEdge(upstream=col("", "b", "x"), downstream=col("", "v", "c")),
        LineageEdge(upstream=col("", "base", "x"), downstream=col("", "a", "x")),
        LineageEdge(upstream=col("", "base", "x"), downstream=col("", "b", "x")),
    ]
    ups = upstream_of([col("", "v", "c")], edges)
    assert [u.column.label for u in ups].count("base.x") == 1
    assert next(u for u in ups if u.column.label == "base.x").path == ["v.c", "a.x", "base.x"]
