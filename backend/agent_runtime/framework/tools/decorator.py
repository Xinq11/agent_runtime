"""Zero-dependency `@tool` decorator that auto-generates JSON Schema from Python type hints.

Supports both sync and async functions with optional `ctx: ExecutionContext` injection:

    @tool(risk_level=RiskLevel.READ)
    async def search_orders(region: str, limit: int = 10, ctx: ExecutionContext = None) -> str:
        \"\"\"Query recent orders by region.\"\"\"
        ...
"""

from __future__ import annotations

import enum
import inspect
import math
from types import SimpleNamespace, UnionType
from typing import Any, Callable, Dict, List, Literal, Optional, Union, get_args, get_origin, get_type_hints

from agent_runtime.framework.core.config import call_sync_or_async
from agent_runtime.framework.core.contracts import ExecutionContext, RiskLevel, ToolResult
from agent_runtime.framework.tools.gateway import _json_value, _schema_error
from agent_runtime.framework.tools.registry import ToolSpec


def _enum_schema(values: List[Any], label: str) -> Dict[str, Any]:
    if not values:
        raise TypeError(f"Empty {label} is not supported in @tool parameters")
    json_types: set[str] = set()
    for val in values:
        if val is None:
            json_types.add("null")
        elif type(val) is bool:
            json_types.add("boolean")
        elif type(val) is int:
            json_types.add("integer")
        elif type(val) is float and math.isfinite(val):
            json_types.add("number")
        elif type(val) is str:
            json_types.add("string")
        else:
            raise TypeError(f"Unsupported {label} value {val!r}; expected JSON primitive")
    schema: Dict[str, Any] = {"enum": values}
    if len(json_types) == 1:
        schema["type"] = next(iter(json_types))
    return schema


def _python_type_to_json_schema(tp: Any) -> Dict[str, Any]:
    origin = get_origin(tp)
    if origin in (Union, UnionType):
        non_none = [arg for arg in get_args(tp) if arg is not type(None)]
        if len(non_none) == 1:
            schema = _python_type_to_json_schema(non_none[0])
            out = dict(schema)
            if "enum" in out and None not in out["enum"]:
                out["enum"] = [*out["enum"], None]
            if isinstance(out.get("type"), str):
                out["type"] = [out["type"], "null"]
            return out
        return {"anyOf": [_python_type_to_json_schema(arg) for arg in get_args(tp)]}
    if origin is Literal:
        return _enum_schema(list(get_args(tp)), "Literal")
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        return _enum_schema([member.value for member in tp], f"Enum {tp.__name__}")
    if tp is type(None):
        return {"type": "null"}
    if tp is Any:
        return {}
    if tp is str:
        return {"type": "string"}
    if tp is bool:
        return {"type": "boolean"}
    if tp is int:
        return {"type": "integer"}
    if tp is float:
        return {"type": "number"}
    if origin in (list, tuple, set) or tp in (list, tuple, set):
        args = get_args(tp)
        if origin is tuple and args and args[-1] is not Ellipsis:
            return {"type": "array", "prefixItems": [_python_type_to_json_schema(arg) for arg in args],
                    "minItems": len(args), "maxItems": len(args)}
        item_schema = _python_type_to_json_schema(args[0]) if args else {}
        return {"type": "array", "items": item_schema}
    if origin is dict or tp is dict:
        args = get_args(tp)
        if len(args) == 2:
            if args[0] not in (str, Any):
                raise TypeError(f"JSON object keys must be strings; use dict[str, T] instead of {tp}")
            return {"type": "object", "additionalProperties": _python_type_to_json_schema(args[1])}
        return {"type": "object"}
    raise TypeError(
        f"Unsupported @tool parameter type: {tp!r}; use str/int/float/bool/list/tuple/set/dict, Literal, or Enum"
    )


def _python_argument(value: Any, annotation: Any) -> Any:
    """Restore Python containers and Enum members from the JSON value accepted by the declared schema."""
    if value is None:
        return None
    origin = get_origin(annotation) or annotation
    types = get_args(annotation)
    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        return annotation(value)
    if origin in (Union, UnionType):
        for branch in types:
            if branch is type(None):
                continue
            if _schema_error(value, _python_type_to_json_schema(branch), "") is None:
                try:
                    return _python_argument(value, branch)
                except (ValueError, TypeError):
                    continue
        raise ValueError(f"argument cannot be bound to {annotation}")
    if not isinstance(value, (list, dict)):
        return value
    if origin is dict and types:
        return {key: _python_argument(item, types[1]) for key, item in value.items()}
    if origin in (list, tuple, set):
        if origin is tuple and types and types[-1] is not Ellipsis:
            return tuple(_python_argument(item, tp) for item, tp in zip(value, types, strict=True))
        item_type = types[0] if types else Any
        return origin(_python_argument(item, item_type) for item in value)
    return value


def _build_schema_from_callable(fn: Callable[..., Any]) -> tuple[dict, Optional[str], dict[str, Any]]:
    sig = inspect.signature(fn)
    namespace = getattr(inspect.unwrap(fn), "__globals__", {})

    required: List[str] = []
    properties: Dict[str, Any] = {}
    annotations = {}
    context_param = None

    for param_name, param in sig.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if param_name == "ctx":
            context_param = param_name
            continue
        # Resolve only exposed parameters. A return annotation is not part of the tool schema.
        hint = str if param.annotation is inspect.Parameter.empty else param.annotation
        try:
            ann = get_type_hints(SimpleNamespace(__annotations__={param_name: hint}), namespace)[param_name]
            if ann is ExecutionContext:
                context_param = param_name
                continue
            prop_schema = _python_type_to_json_schema(ann)
        except (NameError, TypeError) as exc:
            raise TypeError(f"Invalid @tool parameter {fn.__qualname__}.{param_name}: {exc}") from exc
        annotations[param_name] = ann
        if param.default is None:
            if isinstance(prop_schema.get("type"), str):
                prop_schema["type"] = [prop_schema["type"], "null"]
            if "enum" in prop_schema and None not in prop_schema["enum"]:
                prop_schema["enum"] = [*prop_schema["enum"], None]
        raw_default = param.default.value if isinstance(param.default, enum.Enum) else param.default
        default = list(raw_default) if isinstance(raw_default, tuple) else raw_default
        if default is not None and _json_value(default):
            prop_schema["default"] = default
        properties[param_name] = prop_schema
        if param.default is inspect.Parameter.empty:
            required.append(param_name)

    json_schema = {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }
    return json_schema, context_param, annotations


def tool(
    fn: Optional[Callable[..., Any]] = None,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    risk_level: RiskLevel = RiskLevel.READ,
    timeout_sec: float = 10.0,
    bypass_truncation: bool = False,
) -> Any:
    """Turn a regular Python function into a `ToolSpec` with automatic JSON Schema."""

    def _decorate(func: Callable[..., Any]) -> ToolSpec:
        schema, context_param, annotations = _build_schema_from_callable(func)
        tool_name = name or func.__name__
        doc = (description or inspect.getdoc(func) or tool_name).strip().splitlines()[0]

        async def _adapter(args: Dict[str, Any], ctx: ExecutionContext) -> Any:
            try:
                kwargs = {key: _python_argument(value, annotations.get(key, Any)) for key, value in args.items()}
            except (ValueError, TypeError) as exc:
                return ToolResult("", tool_name, f"[invalid_args] {exc}", ok=False, error_code="invalid_args")
            if context_param is not None:
                kwargs[context_param] = ctx
            return await call_sync_or_async(func, **kwargs)

        return ToolSpec(
            name=tool_name,
            description=doc,
            risk_level=risk_level,
            handler=_adapter,
            timeout_sec=timeout_sec,
            bypass_truncation=bypass_truncation,
            parameters_schema=schema,
        )

    if fn is not None:
        return _decorate(fn)
    return _decorate
