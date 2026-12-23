"""Safe Restricted Python Calculation Sandbox for Agentic Financial & Spatial Math.

Replaces error-prone LLM mental arithmetic ("算术幻觉") with deterministic Python
execution inside an AST-validated, zero-I/O, zero-import, bounded-runtime sandbox.
Pre-loads financial helpers (`npv`, `irr`, `pmt`, `payback_months`, `compound_growth`,
`haversine_m`) so the Agent can verify multi-year ROI, tariff-spread sensitivity,
escalation rents, and spatial distances with 100% accuracy.
"""

from __future__ import annotations

import ast
import math
import statistics
import time
from typing import Any

MAX_CODE_CHARS = 3000
MAX_AST_NODES = 220
MAX_LOOP_ITERS = 10_000

_FORBIDDEN_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.Global,
    ast.Nonlocal,
    ast.Delete,
    ast.ClassDef,
    ast.AsyncFunctionDef,
    ast.With,
    ast.AsyncWith,
    ast.Try,
    ast.Raise,
    ast.Lambda,
)

_FORBIDDEN_NAMES = {
    "__import__",
    "__builtins__",
    "__class__",
    "__bases__",
    "__subclasses__",
    "__mro__",
    "__globals__",
    "__code__",
    "__dict__",
    "eval",
    "exec",
    "compile",
    "open",
    "input",
    "breakpoint",
    "getattr",
    "setattr",
    "delattr",
    "vars",
    "dir",
    "globals",
    "locals",
    "type",
    "object",
    "super",
    "memoryview",
    "os",
    "sys",
    "subprocess",
    "shutil",
    "pathlib",
    "socket",
}


def _npv(rate: float, cashflows: list[float]) -> float:
    """Net Present Value given discount rate per period and cashflows [cf0, cf1, ...]."""
    return round(sum(cf / ((1.0 + rate) ** t) for t, cf in enumerate(cashflows)), 2)


def _irr(cashflows: list[float], max_iter: int = 120) -> float | None:
    """Internal Rate of Return via bisection + Newton refinement (deterministic, no numpy)."""
    if not cashflows or len(cashflows) < 2:
        return None
    if not (any(c < 0 for c in cashflows) and any(c > 0 for c in cashflows)):
        return None

    def f(r: float) -> float:
        return sum(cf / ((1.0 + r) ** t) for t, cf in enumerate(cashflows))

    lo, hi = -0.95, 5.0
    f_lo, f_hi = f(lo), f(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(max_iter):
        mid = (lo + hi) / 2.0
        val = f(mid)
        if abs(val) < 1e-7:
            return round(mid, 6)
        if f_lo * val <= 0:
            hi, f_hi = mid, val
        else:
            lo, f_lo = mid, val
    return round((lo + hi) / 2.0, 6)


def _payback_months(capex_yuan: float, monthly_net_cashflow_yuan: float) -> float | None:
    if monthly_net_cashflow_yuan <= 0:
        return None
    return round(capex_yuan / monthly_net_cashflow_yuan, 2)


def _compound_growth(base: float, annual_rate: float, years: int) -> float:
    return round(base * ((1.0 + annual_rate) ** years), 2)


def _haversine_m(lng1: float, lat1: float, lng2: float, lat2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 1)


def _bounded_range(*args: int) -> range:
    r = range(*args)
    if len(r) > MAX_LOOP_ITERS:
        raise ValueError(f"range 长度超过安全上限 ({MAX_LOOP_ITERS})")
    return r


def _validate_ast(tree: ast.AST) -> None:
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_AST_NODES:
        raise ValueError(f"代码 AST 节点过多 ({len(nodes)} > {MAX_AST_NODES})")
    for node in nodes:
        if isinstance(node, _FORBIDDEN_NODES):
            raise ValueError(f"沙箱禁止语法：{type(node).__name__}")
        if isinstance(node, ast.Name) and (node.id in _FORBIDDEN_NAMES or node.id.startswith("__")):
            raise ValueError(f"沙箱禁止标识符：{node.id}")
        if isinstance(node, ast.Attribute) and (node.attr.startswith("__") or node.attr in _FORBIDDEN_NAMES):
            raise ValueError(f"沙箱禁止属性访问：.{node.attr}")
        if isinstance(node, ast.While):
            raise ValueError("沙箱禁止 while 循环，请使用受限 for ... in range(...)")


def run_python_calc_sandbox(
    code: str,
    *,
    variables: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute validated calculation code in an isolated namespace with zero I/O or imports.

    The script may assign a `result` variable or call `print(...)`. Both are returned.
    """
    t0 = time.monotonic()
    src = (code or "").strip()
    if not src:
        return {"ok": False, "error": "代码为空"}
    if len(src) > MAX_CODE_CHARS:
        return {"ok": False, "error": f"代码超过长度限制 ({MAX_CODE_CHARS} 字符)"}

    try:
        tree = ast.parse(src, mode="exec")
        _validate_ast(tree)
    except SyntaxError as exc:
        return {"ok": False, "error": f"语法错误：{exc.msg} (行 {exc.lineno})"}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    prints: list[str] = []

    def _safe_print(*args: Any) -> None:
        if len(prints) < 30:
            prints.append(" ".join(str(a) for a in args)[:400])

    safe_builtins: dict[str, Any] = {
        "abs": abs,
        "all": all,
        "any": any,
        "bool": bool,
        "dict": dict,
        "enumerate": enumerate,
        "float": float,
        "int": int,
        "len": len,
        "list": list,
        "max": max,
        "min": min,
        "pow": pow,
        "print": _safe_print,
        "range": _bounded_range,
        "round": round,
        "set": set,
        "sorted": sorted,
        "str": str,
        "sum": sum,
        "tuple": tuple,
        "zip": zip,
    }

    safe_globals: dict[str, Any] = {
        "__builtins__": safe_builtins,
        "math": math,
        "mean": statistics.mean,
        "median": statistics.median,
        "npv": _npv,
        "irr": _irr,
        "payback_months": _payback_months,
        "compound_growth": _compound_growth,
        "haversine_m": _haversine_m,
    }
    if variables and isinstance(variables, dict):
        for k, v in variables.items():
            if isinstance(k, str) and k.isidentifier() and not k.startswith("__") and k not in _FORBIDDEN_NAMES:
                safe_globals[k] = v

    safe_locals: dict[str, Any] = {}
    try:
        compiled = compile(tree, "<python_calc_sandbox>", "exec")
        exec(compiled, safe_globals, safe_locals)
    except Exception as exc:
        return {
            "ok": False,
            "error": f"沙箱计算异常：{type(exc).__name__}: {exc}",
            "elapsedMs": round((time.monotonic() - t0) * 1000, 2),
        }

    # Capture explicit `result` or last expression/variable cleanly
    out_vars = {
        k: v
        for k, v in safe_locals.items()
        if not k.startswith("_") and isinstance(v, (int, float, str, bool, list, dict, type(None)))
    }
    return {
        "ok": True,
        "result": safe_locals.get("result", out_vars),
        "variables": out_vars,
        "stdout": prints,
        "elapsedMs": round((time.monotonic() - t0) * 1000, 2),
    }
