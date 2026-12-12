"""Frozen data contracts shared between AST extractors, cache, and resolver."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DependsRef:
    """A FastAPI Depends(...) or Security(...) injection reference."""

    caller_symbol: str
    target_expr: str
    is_factory_call: bool
    line: int
    source_kind: str


@dataclass(frozen=True)
class RouterInit:
    """A FastAPI() or APIRouter(...) instantiation in a module."""

    var_name: str
    prefix: str
    dependencies: tuple[DependsRef, ...]
    is_app: bool
    line: int


@dataclass(frozen=True)
class RouterMount:
    """An include_router(child, prefix=..., dependencies=...) mount declaration."""

    parent_var: str
    child_expr: str
    prefix: str
    dependencies: tuple[DependsRef, ...]
    line: int


@dataclass(frozen=True)
class MountHelperDef:
    """A 1-hop helper function wrapping ``app.include_router(router, prefix=...)``."""

    name: str
    params: tuple[str, ...]
    pos_count: int
    defaults: tuple[tuple[str, str], ...]
    parent_expr: str
    parent_is_param: bool
    child_param: str
    prefix_expr: str
    dependencies: tuple[DependsRef, ...]
    line: int


@dataclass(frozen=True)
class MountHelperCall:
    """A candidate call site invoking a 1-hop FastAPI router mount helper."""

    callee_expr: str
    pos_args: tuple[str, ...]
    kw_args: tuple[tuple[str, str], ...]
    line: int


@dataclass(frozen=True)
class RouteDeclaration:
    """A FastAPI route decorator binding a handler to a router and HTTP verb."""

    router_var: str
    handler_symbol: str
    http_method: str
    raw_path: str
    response_model_expr: str
    dependencies: tuple[DependsRef, ...]
    line: int


@dataclass(frozen=True)
class FactoryReturn:
    """Links a DI factory function to an inner closure (<locals>.*) it returns."""

    factory_symbol: str
    returned_symbol: str
    line: int


@dataclass(frozen=True)
class PydanticFieldInfo:
    """A typed field declared on a Pydantic BaseModel subclass."""

    name: str
    annotation: str
    has_default: bool
    alias: str
    line: int


@dataclass(frozen=True)
class PydanticModelInfo:
    """Metadata for a class definition evaluated as a Pydantic BaseModel."""

    model_symbol: str
    bases: tuple[str, ...]
    fields: tuple[PydanticFieldInfo, ...]
    from_attributes: bool


@dataclass(frozen=True)
class AttrAccessRef:
    """An attribute access (`var.attr`) on a variable with a known static type."""

    var_name: str
    attr_name: str
    receiver_type: str
    enclosing_function: str
    file: str
    line: int
    snippet: str = ""


@dataclass(frozen=True)
class JsxPropRef:
    """A prop passed to a capitalized React JSX component."""

    component_name: str
    prop_name: str
    enclosing_function: str
    file: str
    line: int
    snippet: str = ""


@dataclass(frozen=True)
class HttpClientDef:
    """An axios.create({ baseURL: ... }) API client wrapper definition."""

    var_name: str
    base_url: str
    is_exported: bool
    is_default: bool
    file: str
    line: int


@dataclass(frozen=True)
class HttpClientCall:
    """An HTTP method call on an API client wrapper (e.g. api.post('/auth/login'))."""

    receiver_var: str
    method: str
    raw_path: str
    enclosing_function: str
    file: str
    line: int


@dataclass(frozen=True)
class MockRef:
    """A jest.mock(...) or vi.mock(...) target module reference."""

    target_module: str
    enclosing_function: str
    file: str
    line: int
    snippet: str = ""


@dataclass(frozen=True)
class NextRewrite:
    """A static source -> destination rewrite entry in next.config.*."""

    source: str
    destination: str
    file: str
    line: int


@dataclass(frozen=True)
class BlindSpot:
    """A statically unresolvable dynamic construct surfaced explicitly."""

    file: str
    enclosing_symbol: str
    line: int
    kind: str
    snippet: str
    severity: str


@dataclass(frozen=True)
class DbTableDef:
    """A database table definition extracted from SQLAlchemy, Prisma, or Drizzle."""

    table_name: str
    model_symbol: str
    file: str
    columns: tuple[str, ...]
    line: int
    orm: str  # "sqlalchemy" | "alembic" | "prisma" | "drizzle"


@dataclass(frozen=True)
class DbTableRef:
    """An ORM query, migration step, or raw SQL reference touching a DB table."""

    table_name: str
    column_name: str | None
    caller_symbol: str
    file: str
    line: int
    access_kind: str  # "query" | "migration" | "raw_sql"


@dataclass(frozen=True)
class ServerActionDef:
    """A Next.js 'use server' module export or inline Server Action definition."""

    action_name: str
    symbol: str
    kind: str  # "module_action" | "inline_action"
    is_exported: bool
    is_default: bool
    is_async: bool
    file: str
    line: int


@dataclass(frozen=True)
class ServerActionRef:
    """A call, form action, button formAction, or React hook binding to a Server Action."""

    action_expr: str
    # "direct_call" | "form_action" | "button_form_action" | "use_action_state" | "use_form_state"
    trigger_kind: str
    enclosing_function: str
    file: str
    line: int
    snippet: str = ""


@dataclass(frozen=True)
class ComponentPropSpec:
    """Known prop names accepted by a typed TS/TSX React component."""

    component_symbol: str
    prop_names: tuple[str, ...]
    props_type: str = ""


@dataclass(frozen=True)
class SysPathMutation:
    """A top-level static ``sys.path.insert`` / ``append`` call extracted from Python AST."""

    kind: str
    target_path: str
    line: int
    insert_index: int | None = None
    evaluatable: bool = True


def deserialize_depends_ref(data: dict[str, Any]) -> DependsRef:
    """Reconstruct a frozen DependsRef from cached JSON data."""
    return DependsRef(
        caller_symbol=str(data.get("caller_symbol", "")),
        target_expr=str(data.get("target_expr", "")),
        is_factory_call=bool(data.get("is_factory_call", False)),
        line=int(data.get("line", 0)),
        source_kind=str(data.get("source_kind", "")),
    )


def deserialize_router_init(data: dict[str, Any]) -> RouterInit:
    """Reconstruct a frozen RouterInit from cached JSON data."""
    return RouterInit(
        var_name=str(data.get("var_name", "")),
        prefix=str(data.get("prefix", "")),
        dependencies=tuple(deserialize_depends_ref(d) for d in data.get("dependencies", [])),
        is_app=bool(data.get("is_app", False)),
        line=int(data.get("line", 0)),
    )


def deserialize_router_mount(data: dict[str, Any]) -> RouterMount:
    """Reconstruct a frozen RouterMount from cached JSON data."""
    return RouterMount(
        parent_var=str(data.get("parent_var", "")),
        child_expr=str(data.get("child_expr", "")),
        prefix=str(data.get("prefix", "")),
        dependencies=tuple(deserialize_depends_ref(d) for d in data.get("dependencies", [])),
        line=int(data.get("line", 0)),
    )


def deserialize_mount_helper_def(data: dict[str, Any]) -> MountHelperDef:
    """Reconstruct a frozen MountHelperDef from cached JSON data."""
    return MountHelperDef(
        name=str(data.get("name", "")),
        params=tuple(str(p) for p in data.get("params", [])),
        pos_count=int(data.get("pos_count", 0)),
        defaults=tuple((str(k), str(v)) for k, v in data.get("defaults", [])),
        parent_expr=str(data.get("parent_expr", "")),
        parent_is_param=bool(data.get("parent_is_param", False)),
        child_param=str(data.get("child_param", "")),
        prefix_expr=str(data.get("prefix_expr", "")),
        dependencies=tuple(deserialize_depends_ref(d) for d in data.get("dependencies", [])),
        line=int(data.get("line", 0)),
    )


def deserialize_mount_helper_call(data: dict[str, Any]) -> MountHelperCall:
    """Reconstruct a frozen MountHelperCall from cached JSON data."""
    return MountHelperCall(
        callee_expr=str(data.get("callee_expr", "")),
        pos_args=tuple(str(a) for a in data.get("pos_args", [])),
        kw_args=tuple((str(k), str(v)) for k, v in data.get("kw_args", [])),
        line=int(data.get("line", 0)),
    )


def deserialize_route_declaration(data: dict[str, Any]) -> RouteDeclaration:
    """Reconstruct a frozen RouteDeclaration from cached JSON data."""
    return RouteDeclaration(
        router_var=str(data.get("router_var", "")),
        handler_symbol=str(data.get("handler_symbol", "")),
        http_method=str(data.get("http_method", "")),
        raw_path=str(data.get("raw_path", "")),
        response_model_expr=str(data.get("response_model_expr", "")),
        dependencies=tuple(deserialize_depends_ref(d) for d in data.get("dependencies", [])),
        line=int(data.get("line", 0)),
    )


def deserialize_pydantic_model(data: dict[str, Any]) -> PydanticModelInfo:
    """Reconstruct a frozen PydanticModelInfo from cached JSON data."""
    return PydanticModelInfo(
        model_symbol=str(data["model_symbol"]),
        bases=tuple(str(b) for b in data.get("bases", [])),
        fields=tuple(
            PydanticFieldInfo(
                name=str(f["name"]),
                annotation=str(f.get("annotation", "")),
                has_default=bool(f.get("has_default", False)),
                alias=str(f.get("alias", "")),
                line=int(f.get("line", 0)),
            )
            for f in data.get("fields", [])
        ),
        from_attributes=bool(data.get("from_attributes", False)),
    )


def deserialize_component_prop_spec(data: dict[str, Any]) -> ComponentPropSpec:
    """Reconstruct a frozen ComponentPropSpec from cached JSON data."""
    return ComponentPropSpec(
        component_symbol=str(data["component_symbol"]),
        prop_names=tuple(str(p) for p in data.get("prop_names", [])),
        props_type=str(data.get("props_type", "")),
    )


def deserialize_sys_path_mutation(data: dict[str, Any]) -> SysPathMutation:
    """Reconstruct a frozen SysPathMutation from cached JSON data."""
    raw_idx = data.get("insert_index")
    return SysPathMutation(
        kind=str(data["kind"]),
        target_path=str(data.get("target_path", "")),
        line=int(data["line"]),
        insert_index=None if raw_idx is None else int(raw_idx),
        evaluatable=bool(data.get("evaluatable", True)),
    )


def deserialize_db_table_def(data: dict[str, Any], default_file: str = "") -> DbTableDef:
    """Reconstruct a frozen DbTableDef from cached JSON data."""
    return DbTableDef(
        table_name=str(data["table_name"]),
        model_symbol=str(data["model_symbol"]),
        file=str(data.get("file", default_file)),
        columns=tuple(str(c) for c in data.get("columns", [])),
        line=int(data["line"]),
        orm=str(data["orm"]),
    )


def deserialize_db_table_ref(data: dict[str, Any], default_file: str = "") -> DbTableRef:
    """Reconstruct a frozen DbTableRef from cached JSON data."""
    return DbTableRef(
        table_name=str(data["table_name"]),
        column_name=None if data.get("column_name") is None else str(data["column_name"]),
        caller_symbol=str(data.get("caller_symbol", "")),
        file=str(data.get("file", default_file)),
        line=int(data["line"]),
        access_kind=str(data.get("access_kind", "")),
    )


def deserialize_server_action_def(
    data: dict[str, Any], default_file: str = ""
) -> ServerActionDef:
    """Reconstruct a frozen ServerActionDef from cached JSON data."""
    return ServerActionDef(
        action_name=str(data["action_name"]),
        symbol=str(data["symbol"]),
        kind=str(data["kind"]),
        is_exported=bool(data.get("is_exported", False)),
        is_default=bool(data.get("is_default", False)),
        is_async=bool(data.get("is_async", False)),
        file=str(data.get("file", default_file)),
        line=int(data["line"]),
    )


def deserialize_server_action_ref(
    data: dict[str, Any], default_file: str = ""
) -> ServerActionRef:
    """Reconstruct a frozen ServerActionRef from cached JSON data."""
    return ServerActionRef(
        action_expr=str(data["action_expr"]),
        trigger_kind=str(data["trigger_kind"]),
        enclosing_function=str(data.get("enclosing_function", "")),
        file=str(data.get("file", default_file)),
        line=int(data["line"]),
        snippet=str(data.get("snippet", "")),
    )


def deserialize_structured_type(data: dict[str, Any]) -> StructuredTypeInfo:
    """Reconstruct a frozen StructuredTypeInfo from cached JSON data."""
    fields = tuple(
        StructuredFieldInfo(
            name=str(f["name"]),
            annotation=str(f.get("annotation", "")),
            has_default=bool(f.get("has_default", False)),
            kw_only=bool(f.get("kw_only", False)),
            required=bool(f.get("required", True)),
            line=int(f.get("line", 0)),
        )
        for f in data.get("fields", [])
    )
    return StructuredTypeInfo(
        type_symbol=str(data["type_symbol"]),
        kind=str(data["kind"]),
        bases=tuple(str(b) for b in data.get("bases", [])),
        fields=fields,
        frozen=bool(data.get("frozen", False)),
        kw_only=bool(data.get("kw_only", False)),
        total=bool(data.get("total", True)),
    )


def deserialize_structured_usage(
    data: dict[str, Any], default_file: str = ""
) -> StructuredTypeUsage:
    """Reconstruct a frozen StructuredTypeUsage from cached JSON data."""
    return StructuredTypeUsage(
        target_expr=str(data["target_expr"]),
        usage_kind=str(data["usage_kind"]),
        enclosing_function=str(data.get("enclosing_function", "")),
        file=str(data.get("file", default_file)),
        line=int(data["line"]),
        positional_arg_count=int(data.get("positional_arg_count", 0)),
    )


@dataclass(frozen=True)
class StructuredFieldInfo:
    """A typed field declared on a @dataclass, TypedDict, or NamedTuple."""

    name: str
    annotation: str
    has_default: bool
    kw_only: bool
    required: bool
    line: int


@dataclass(frozen=True)
class StructuredTypeInfo:
    """Metadata for a Python dataclass, TypedDict, or NamedTuple schema."""

    type_symbol: str
    kind: str  # "dataclass" | "typed_dict" | "named_tuple"
    bases: tuple[str, ...]
    fields: tuple[StructuredFieldInfo, ...]
    frozen: bool
    kw_only: bool
    total: bool


@dataclass(frozen=True)
class StructuredTypeUsage:
    """Consumer usage classification for a structured data type."""

    target_expr: str
    usage_kind: str  # "instantiate" | "unpack_or_serialize" | "subclass" | "annotation_only"
    enclosing_function: str
    file: str
    line: int
    positional_arg_count: int = 0


BLIND_SPOT_SEVERITY_ORDER: dict[str, int] = {"high": 0, "medium": 1, "low": 2}
HTTP_VERBS: frozenset[str] = frozenset({"get", "post", "put", "patch", "delete", "request"})


def line_snippet(lines: list[str], line_num: int) -> str:
    """Return a single stripped source line snippet for 1-based ``line_num``."""
    if not lines or line_num < 1 or line_num > len(lines):
        return ""
    return lines[line_num - 1].strip()


def finalize_blind_spots(spots: list[BlindSpot]) -> tuple[BlindSpot, ...]:
    """Deduplicate and deterministically sort extracted BlindSpot records."""
    dedup = {(s.file, s.enclosing_symbol, s.line, s.kind): s for s in spots}
    ordered = sorted(
        dedup.values(),
        key=lambda s: (
            BLIND_SPOT_SEVERITY_ORDER.get(s.severity, 9),
            s.file,
            s.line,
            s.kind,
            s.enclosing_symbol,
        ),
    )
    return tuple(ordered)
