"""Zero-dependency `@tool` decorator that auto-generates JSON Schema from Python type hints.

Supports both sync and async functions with optional `ctx: ExecutionContext` injection:

    @tool(risk_level=RiskLevel.READ)
    async def search_orders(region: str, limit: int = 10, ctx: ExecutionContext = None) -> str:
        \"\"\"Query recent orders by region.\"\"\"
        ...
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace, UnionType
from typing import Any, Callable, Dict, List, Optional, Union, get_args, get_origin, get_type_hints

from agent_runtime.framework.core.config import call_sync_or_async
from agent_runtime.framework.core.contracts import ExecutionContext, RiskLevel, ToolResult
from agent_runtime.framework.tools.gateway import _json_value, _schema_error
from agent_runtime.framework.tools.registry import ToolSpec


def _python_type_to_json_schema(tp: Any) -> Dict[str, Any]:
    origin = get_origin(tp)
    if origin in (Union, UnionType):
        non_none = [arg for arg in get_args(tp) if arg is not type(None)]
        if len(non_none) == 1:
            schema = _python_type_to_json_schema(non_none[0])
            return {**schema, "type": [schema["type"], "null"]} if "type" in schema else schema
        return {"anyOf": [_python_type_to_json_schema(arg) for arg in get_args(tp)]}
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
    return {"type": "string"}


def _python_argument(value: Any, annotation: Any) -> Any:
    """Restore Python containers from the JSON value accepted by the declared schema."""
    if value is None or not isinstance(value, (list, dict)):
        return value
    origin = get_origin(annotation) or annotation
    types = get_args(annotation)
    if origin in (Union, UnionType):
        for branch in types:
            if _schema_error(value, _python_type_to_json_schema(branch), "") is None:
                try:
                    return _python_argument(value, branch)
                except (ValueError, TypeError):
                    continue
        raise ValueError(f"argument cannot be bound to {annotation}")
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
        if param.default is None and isinstance(prop_schema.get("type"), str):
            prop_schema["type"] = [prop_schema["type"], "null"]
        default = list(param.default) if isinstance(param.default, tuple) else param.default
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
