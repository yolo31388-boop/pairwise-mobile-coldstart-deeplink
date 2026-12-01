"""移动端冷启动：闪屏、深链、令牌刷新、路由恢复与启动埋点。

冷启动阶段最容易出错的几段逻辑彼此耦合，本模块把它们拆成独立组件，
再用一条确定性的内存流水线串起来：

    load_coldstart -> build_coldstart -> render_coldstart
                                        |-> validate_coldstart
                                        |-> metrics_coldstart
                                        |-> audit_coldstart
                                        |-> replay_coldstart
    determinism_coldstart

设计约束：

* 所有时间都是相对进程启动的毫秒整数（int），不读取系统时钟；
* 所有决策都是纯内存计算，不使用随机数，因此可以逐事件回放；
* 每个公开函数都接受 ``None``、标量、事件列表或场景 dict。标量会被当成
  场景种子，这样契约测试里的 ``fn(1)`` 也能得到完整、可解释的结果。
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import parse_qsl, urlsplit

__all__ = [
    "cst_splash_firstframe",
    "cst_deeplink_defer",
    "cst_token_singleflight",
    "cst_route_restore",
    "cst_visible_anchor",
    "cst_telemetry_dedup",
    "load_coldstart",
    "build_coldstart",
    "render_coldstart",
    "validate_coldstart",
    "metrics_coldstart",
    "audit_coldstart",
    "fallback_coldstart",
    "determinism_coldstart",
    "replay_coldstart",
]

ROUTE_STORAGE_KEY = "coldstart.route_stack"
ROUTE_SCHEMA_VERSION = 2
LEGACY_FIXED_SPLASH_CLOSE_MS = 2000
LAUNCH_EVENT_NAMES = frozenset(
    {"launch", "startup", "app_start", "app_launch", "first_visible", "visible"}
)


# ---------------------------------------------------------------------------
# 场景定义与归一化
# ---------------------------------------------------------------------------

DEFAULT_SCENARIO: dict[str, Any] = {
    "scenario_id": "default",
    "seed": 0,
    "launch_at_ms": 0,
    "events": [],
    "splash": {
        "shown_at_ms": 0,
        "hard_timeout_ms": 8000,
        "min_visible_ms": 0,
        "legacy_fixed_close_ms": LEGACY_FIXED_SPLASH_CLOSE_MS,
    },
    "first_frame": {"at_ms": 1200, "drawn": True},
    "auth": {
        "restore_delay_ms": 900,
        "authenticated": False,
        "login_required": True,
        "login_completed_at_ms": None,
    },
    "deep_link": {
        "uri": "app://promo/42",
        "received_at_ms": 0,
        "requires_login": True,
    },
    "token": {
        "requests": [
            {"at_ms": 0},
            {"at_ms": 0},
            {"at_ms": 0},
        ],
        "refresh_cost_ms": 300,
    },
    "route": {
        "persisted_stack": ["home", "orders", "detail"],
        "memory_stack": ["home", "detail"],
        "schema_version": ROUTE_SCHEMA_VERSION,
        "max_depth": 32,
    },
    "storage": {},
    "telemetry": {
        "session_id": "session-default",
        "events": [],
    },
}

# 仅在完全没有场景描述时（None / 标量种子）使用的示例事件，用来演示
# 「闪屏期间提前上报 → 丢弃」「同会话重复上报 → 去重」。
EXAMPLE_TELEMETRY_EVENTS: list[dict[str, Any]] = [
    {"name": "launch", "at_ms": 50, "session_id": "session-default"},
    {"name": "first_visible", "at_ms": 1200, "session_id": "session-default"},
    {"name": "first_visible", "at_ms": 1205, "session_id": "session-default"},
]

_ALIASES = {
    "splash_shown_ms": ("splash", "shown_at_ms"),
    "splash_shown_at_ms": ("splash", "shown_at_ms"),
    "splash_timeout_ms": ("splash", "hard_timeout_ms"),
    "timeout_ms": ("splash", "hard_timeout_ms"),
    "first_frame_ms": ("first_frame", "at_ms"),
    "first_frame_at_ms": ("first_frame", "at_ms"),
    "splash_close_ms": ("splash", "legacy_fixed_close_ms"),
    "login_delay_ms": ("auth", "restore_delay_ms"),
    "auth_delay_ms": ("auth", "restore_delay_ms"),
    "restore_delay_ms": ("auth", "restore_delay_ms"),
    "login_completed_at_ms": ("auth", "login_completed_at_ms"),
}


def _deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _seed_from(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        return int(digest[:8], 16)
    return 0


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return default
    return default


def _json_load(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None
    return value


def _has_scenario_input(raw: Any) -> bool:
    """是否存在真正的场景描述（而非 None / 标量种子）。"""
    if raw is None:
        return False
    if isinstance(raw, Mapping):
        return True
    if isinstance(raw, (bytes, bytearray)):
        return False
    if isinstance(raw, Sequence) and not isinstance(raw, str):
        return bool(raw)
    return isinstance(raw, str) and bool(raw.strip().startswith(("{", "[")))


def normalize_scenario(raw: Any = None) -> dict[str, Any]:
    """把任意入参归一化成一个完整场景，不修改传入对象。

    该函数是幂等的：对已归一化的场景再次调用，事件不会被重复合并。
    """
    user_events: list[Any] | None = None
    user_telemetry_events: Any = None
    if raw is None:
        extra: dict[str, Any] = {}
    elif isinstance(raw, Mapping):
        extra = copy.deepcopy(dict(raw))
        raw_events = extra.get("events")
        if isinstance(raw_events, Sequence) and not isinstance(
            raw_events, (str, bytes, bytearray)
        ):
            user_events = list(raw_events)
        raw_telemetry = extra.get("telemetry")
        if isinstance(raw_telemetry, Mapping):
            user_telemetry_events = raw_telemetry.get("events")
    elif isinstance(raw, str):
        parsed = _json_load(raw)
        if isinstance(parsed, Mapping):
            extra = copy.deepcopy(dict(parsed))
        else:
            extra = {"seed": _seed_from(raw), "scenario_id": f"seed-{_seed_from(raw)}"}
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        extra = {"events": list(raw)}
    else:
        seed = _seed_from(raw)
        extra = {"seed": seed, "scenario_id": f"seed-{seed}"}

    # 顶层别名平移到嵌套字段，兼容扁平的调用方式。
    for alias, (section, key) in _ALIASES.items():
        if alias in extra:
            value = extra.pop(alias)
            target = extra.setdefault(section, {})
            if isinstance(target, Mapping):
                extra[section] = _deep_merge(target, {key: value})
            else:
                extra[section] = {key: value}

    if "deep_link_uri" in extra:
        extra["deep_link"] = _deep_merge(
            extra.get("deep_link") if isinstance(extra.get("deep_link"), Mapping) else {},
            {"uri": extra.pop("deep_link_uri")},
        )
    if isinstance(extra.get("deep_link"), str):
        extra["deep_link"] = {"uri": extra["deep_link"]}

    scenario = _deep_merge(DEFAULT_SCENARIO, extra)
    scenario["seed"] = _as_int(scenario.get("seed"), 0)

    # 深链的目标与参数由 uri 推导（或反过来补齐 uri），保证两种写法等价。
    deep_link = scenario.get("deep_link")
    if isinstance(deep_link, Mapping):
        deep_link = dict(deep_link)
        if deep_link.get("uri"):
            derived_target, derived_params = _parse_uri(str(deep_link["uri"]))
            deep_link.setdefault("target", derived_target)
            if "params" not in deep_link:
                deep_link["params"] = derived_params
        else:
            target = deep_link.get("target") or "home"
            params = deep_link.get("params")
            if not isinstance(params, Mapping):
                params = {}
            query = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
            deep_link["uri"] = f"app://{target}" + (f"?{query}" if query else "")
        scenario["deep_link"] = deep_link

    # 事件既可放在顶层，也可放在 telemetry.events；两者合并但避免重复。
    events: list[Any] = list(user_events) if user_events is not None else []
    if isinstance(user_telemetry_events, Sequence) and not isinstance(
        user_telemetry_events, (str, bytes, bytearray)
    ):
        for event in user_telemetry_events:
            if event not in events:
                events.append(copy.deepcopy(event))
    scenario["events"] = events
    telemetry = scenario.get("telemetry")
    if isinstance(telemetry, Mapping):
        scenario["telemetry"] = dict(telemetry, events=copy.deepcopy(events))

    if not _has_scenario_input(raw):
        # None / 标量种子没有提供任何场景信息，附上示例事件做演示。
        for event in EXAMPLE_TELEMETRY_EVENTS:
            if event not in scenario["events"]:
                scenario["events"].append(copy.deepcopy(event))
        scenario["telemetry"] = copy.deepcopy(scenario["telemetry"])
        scenario["telemetry"]["events"] = copy.deepcopy(scenario["events"])

    storage = scenario.get("storage")
    if not isinstance(storage, Mapping):
        scenario["storage"] = {}
    return scenario


def _with_kwargs(scenario: Any, kwargs: Mapping[str, Any]) -> Any:
    if not kwargs:
        return scenario
    if isinstance(scenario, Mapping):
        return _deep_merge(scenario, kwargs)
    merged: dict[str, Any] = dict(kwargs)
    if scenario is not None:
        if isinstance(scenario, (int, float, str, bool)):
            merged.setdefault("seed", _seed_from(scenario))
        elif isinstance(scenario, Sequence):
            merged.setdefault("events", list(scenario))
    return merged


def _parse_uri(uri: str) -> tuple[str, dict[str, str]]:
    """从深链推导目标路由与查询参数。

    ``app://order/9?x=1`` -> 目标 ``order``、参数 ``{"x": "1", "id": "9"}``。
    """
    try:
        split = urlsplit(uri)
    except ValueError:
        return "home", {}
    parts = [p for p in split.path.split("/") if p]
    params = dict(parse_qsl(split.query, keep_blank_values=True))
    if split.netloc:
        # 自定义 scheme 的主机名就是页面，路径首段若是 id 则作为参数。
        if not parts:
            return split.netloc, params
        if parts[0].isdigit():
            params.setdefault("id", parts[0])
            return split.netloc, params
        return parts[0], params
    if not parts:
        return "home", params
    return parts[0], params


def _event_name(event: Mapping[str, Any]) -> str:
    raw = (
        event.get("type")
        or event.get("kind")
        or event.get("name")
        or event.get("event")
        or ""
    )
    return str(raw).strip().lower().replace("-", "_").replace(" ", "_")


def _event_at(event: Mapping[str, Any]) -> int:
    for key in ("at_ms", "ts", "timestamp", "time_ms", "at"):
        if key in event:
            return _as_int(event.get(key), 0)
    return 0


def _timeline(scenario: Mapping[str, Any]) -> dict[str, Any]:
    """从显式字段和事件流中提取关键时间点。

    事件流代表运行期的真实观测，优先级高于配置值：只要事件里出现对应的
    生命周期事件，就以其中最早的一次为准。
    """
    splash = scenario.get("splash") or {}
    first_frame_cfg = scenario.get("first_frame") or {}
    auth = scenario.get("auth") or {}

    splash_times: list[int] = []
    frame_times: list[int] = []
    login_times: list[int] = []
    for event in scenario.get("events") or []:
        if not isinstance(event, Mapping):
            continue
        name = _event_name(event)
        at = _event_at(event)
        if name in {"first_frame", "firstframe", "frame_drawn", "first_draw"}:
            frame_times.append(at)
        elif name in {"splash_shown", "splash_show", "cold_start_begin"}:
            splash_times.append(at)
        elif name in {"login_complete", "login_completed", "auth_ready", "auth_restored"}:
            login_times.append(at)

    shown_at = (
        min(splash_times) if splash_times else _as_int(splash.get("shown_at_ms"), 0)
    )
    drawn = bool(first_frame_cfg.get("drawn", True))
    if frame_times:
        first_frame_at: int | None = min(frame_times)
        drawn = True
    elif drawn:
        cfg_first_frame = first_frame_cfg.get("at_ms")
        first_frame_at = _as_int(cfg_first_frame, 1200) if cfg_first_frame is not None else 1200
    else:
        first_frame_at = None

    if login_times:
        login_completed = min(login_times)
        login_from_event = True
    else:
        login_completed = auth.get("login_completed_at_ms")
        if login_completed is not None:
            login_completed = _as_int(login_completed)
        login_from_event = False

    return {
        "splash_shown_at_ms": shown_at,
        "first_frame_at_ms": first_frame_at,
        "first_frame_drawn": drawn and first_frame_at is not None,
        "login_completed_at_ms": login_completed,
        "login_completed_from_event": login_from_event,
    }


def _login_completed_at(scenario: Mapping[str, Any], timeline: Mapping[str, Any]) -> int | None:
    auth = scenario.get("auth") or {}
    if timeline.get("login_completed_at_ms") is not None:
        return _as_int(timeline.get("login_completed_at_ms"))
    if auth.get("authenticated"):
        return 0
    if auth.get("login_required", True):
        return max(0, _as_int(auth.get("restore_delay_ms"), 0))
    return 0


# ---------------------------------------------------------------------------
# 1. 闪屏：按首帧就绪关闭，而不是固定两秒
# ---------------------------------------------------------------------------


def cst_splash_firstframe(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """计算闪屏关闭时间。

    关闭时间取「首帧就绪」与「最短展示时长」的较大值，并受硬超时封顶；
    固定 2000ms 的旧逻辑只作为对照，不参与决策。
    """
    scenario = normalize_scenario(_with_kwargs(scenario, kwargs))
    splash = scenario["splash"]
    timeline = _timeline(scenario)

    shown = _as_int(timeline["splash_shown_at_ms"], 0)
    timeout = max(0, _as_int(splash.get("hard_timeout_ms"), 8000))
    min_visible = max(0, _as_int(splash.get("min_visible_ms"), 0))
    legacy = _as_int(splash.get("legacy_fixed_close_ms"), LEGACY_FIXED_SPLASH_CLOSE_MS)
    first_frame = timeline["first_frame_at_ms"]
    deadline = shown + timeout

    if timeline["first_frame_drawn"] and first_frame is not None:
        candidate = max(_as_int(first_frame), shown + min_visible)
        if candidate <= deadline:
            close_at = candidate
            reason = "first_frame"
            closed_on_first_frame = True
        else:
            close_at = deadline
            reason = "timeout"
            closed_on_first_frame = False
    else:
        close_at = deadline
        reason = "timeout" if timeout > 0 else "no_first_frame"
        closed_on_first_frame = False

    return {
        "scenario_id": scenario.get("scenario_id"),
        "shown_at_ms": shown,
        "first_frame_at_ms": first_frame,
        "close_at_ms": close_at,
        "close_reason": reason,
        "reason": reason,
        "held_ms": max(0, close_at - shown),
        "closed_on_first_frame": closed_on_first_frame,
        "fixed_2s_ignored": close_at != shown + legacy or not closed_on_first_frame,
        "legacy_fixed_close_ms": legacy,
        "hard_timeout_ms": timeout,
        "min_visible_ms": min_visible,
        "splash_visible": close_at > shown,
        "ok": reason != "no_first_frame",
    }


# ---------------------------------------------------------------------------
# 2. 深链：登录态恢复完成后再投递
# ---------------------------------------------------------------------------


def cst_deeplink_defer(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """深链不抢跑：需要登录时挂起，登录完成后投递。"""
    scenario = normalize_scenario(_with_kwargs(scenario, kwargs))
    timeline = _timeline(scenario)
    deep = scenario.get("deep_link") or {}
    auth = scenario.get("auth") or {}

    if isinstance(deep, str):
        target, params = _parse_uri(deep)
        deep = {"uri": deep, "target": target, "params": params}
    uri = deep.get("uri") or deep.get("url") or deep.get("link") or ""
    if uri:
        derived_target, derived_params = _parse_uri(str(uri))
    else:
        derived_target, derived_params = "home", {}
    target = deep.get("target") or deep.get("route") or derived_target
    params = deep.get("params") if isinstance(deep.get("params"), Mapping) else derived_params
    received_at = _as_int(deep.get("received_at_ms"), 0)
    requires_login = bool(
        deep.get("requires_login", deep.get("login_required", auth.get("login_required", True)))
    )
    login_at = _login_completed_at(scenario, timeline)
    login_at = 0 if login_at is None else login_at

    if requires_login:
        deliver_at = max(received_at, login_at)
        deferred = deliver_at > received_at
        reason = "after_login"
    else:
        deliver_at = received_at
        deferred = False
        reason = "no_login_required"

    return {
        "scenario_id": scenario.get("scenario_id"),
        "uri": uri,
        "target": target,
        "route": target,
        "params": dict(params),
        "received_at_ms": received_at,
        "deliver_at_ms": deliver_at,
        "delivered": bool(uri or target),
        "deferred": deferred,
        "deferred_until_login": deferred,
        "requires_login": requires_login,
        "login_completed_at_ms": login_at,
        "reason": reason,
        "consumed_before_login": deliver_at < login_at if requires_login else False,
        "pending_before_login": deferred,
        "pending": deferred,
    }


# ---------------------------------------------------------------------------
# 3. 令牌刷新：并发请求单飞合并
# ---------------------------------------------------------------------------


def _normalize_token_requests(raw: Any) -> list[int]:
    if raw is None:
        return [0, 0, 0]
    if isinstance(raw, bool):
        return [0]
    if isinstance(raw, (int, float)):
        return [0] * max(0, int(raw))
    if isinstance(raw, Mapping):
        raw = raw.get("times") or raw.get("requests") or raw.get("at_ms") or []
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        times: list[int] = []
        for item in raw:
            if isinstance(item, Mapping):
                times.append(_as_int(item.get("at_ms", item.get("at", 0)), 0))
            else:
                times.append(_as_int(item, 0))
        return times
    return [0]


def cst_token_singleflight(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """同一刷新窗口内的请求合并成一次刷新调用。

    请求在途期间到达的调用会挂到同一次调用上；刷新完成后到达的请求才会
    开启下一次调用，并拿到新令牌。
    """
    scenario = normalize_scenario(_with_kwargs(scenario, kwargs))
    token = scenario.get("token") or {}
    requests = _normalize_token_requests(token.get("requests", scenario.get("token_requests")))
    cost = max(1, _as_int(token.get("refresh_cost_ms", token.get("latency_ms")), 300))

    calls: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    # 按到达时间排序，但保留原始请求下标，乱序输入也能得到正确合并结果。
    ordered = sorted(enumerate(requests), key=lambda pair: (pair[1], pair[0]))
    for index, at in ordered:
        current = calls[-1] if calls else None
        if current is not None and at < current["end_at_ms"]:
            current["joined"] += 1
            call = current
            joined = True
        else:
            call = {
                "call_id": len(calls) + 1,
                "start_at_ms": at,
                "end_at_ms": at + cost,
                "token": f"token-{len(calls) + 1}",
                "joined": 1,
            }
            calls.append(call)
            joined = False
        results.append(
            {
                "request_index": index,
                "requested_at_ms": at,
                "call_id": call["call_id"],
                "token": call["token"],
                "joined_in_flight": joined,
                "stale_token": False,
                "completed_at_ms": call["end_at_ms"],
            }
        )

    refresh_calls = len(calls)
    coalesced = len(requests) - refresh_calls
    return {
        "scenario_id": scenario.get("scenario_id"),
        "request_count": len(requests),
        "refresh_calls": refresh_calls,
        "refresh_count": refresh_calls,
        "coalesced_count": coalesced,
        "shared_count": sum(c["joined"] - 1 for c in calls),
        "singleflight": True,
        "concurrent_requests_merged": coalesced > 0,
        "calls": calls,
        "results": results,
        "stale_token_uses": sum(1 for r in results if r["stale_token"]),
        "refresh_cost_ms": cost,
        "ok": True,
    }


# ---------------------------------------------------------------------------
# 4. 路由栈：从持久化状态恢复，而不是内存快照
# ---------------------------------------------------------------------------


def _route_entries(raw: Any) -> list[dict[str, Any]] | None:
    parsed = _json_load(raw)
    if parsed is None and isinstance(raw, str):
        return None
    if isinstance(parsed, Mapping):
        for key in ("stack", "route_stack", "routes", "entries"):
            if key in parsed:
                return _route_entries(parsed[key])
        return None
    if isinstance(parsed, Sequence) and not isinstance(parsed, (str, bytes, bytearray)):
        entries: list[dict[str, Any]] = []
        for item in parsed:
            if isinstance(item, str) and item.strip():
                entries.append({"route": item.strip(), "name": item.strip(), "params": {}})
            elif isinstance(item, Mapping):
                name = item.get("route") or item.get("name") or item.get("path")
                if name:
                    entry = {"route": str(name), "name": str(name), "params": {}}
                    params = item.get("params")
                    if isinstance(params, Mapping):
                        entry["params"] = dict(params)
                    entries.append(entry)
        return entries
    return None


def _route_source(scenario: Mapping[str, Any]) -> tuple[list[dict[str, Any]] | None, str, list[str]]:
    warnings: list[str] = []
    route = scenario.get("route") if isinstance(scenario.get("route"), Mapping) else {}
    storage = scenario.get("storage") if isinstance(scenario.get("storage"), Mapping) else {}

    persisted: Any = None
    if "persisted_route_stack" in scenario:
        persisted = scenario.get("persisted_route_stack")
    elif ROUTE_STORAGE_KEY in storage:
        # 真实持久化存储优先于默认场景里的示例栈。
        persisted = storage.get(ROUTE_STORAGE_KEY)
    elif "route_stack" in storage:
        persisted = storage.get("route_stack")
    elif "persisted_stack" in route:
        persisted = route.get("persisted_stack")
    elif "persisted" in route and isinstance(route.get("persisted"), Sequence):
        persisted = route.get("persisted")

    parsed_persisted = _json_load(persisted)
    if isinstance(parsed_persisted, Mapping):
        version = parsed_persisted.get("schema_version", ROUTE_SCHEMA_VERSION)
        if _as_int(version, ROUTE_SCHEMA_VERSION) != ROUTE_SCHEMA_VERSION:
            warnings.append(f"route schema mismatch: {version}")
            return None, "persistence_invalid", warnings
        persisted = (
            parsed_persisted.get("stack")
            or parsed_persisted.get("route_stack")
            or parsed_persisted.get("routes")
        )
    elif isinstance(persisted, Mapping):
        version = persisted.get("schema_version", ROUTE_SCHEMA_VERSION)
        if _as_int(version, ROUTE_SCHEMA_VERSION) != ROUTE_SCHEMA_VERSION:
            warnings.append(f"route schema mismatch: {version}")
            return None, "persistence_invalid", warnings
        persisted = persisted.get("stack") or persisted.get("route_stack") or persisted.get("routes")

    entries = _route_entries(persisted)
    if entries is None:
        return None, "persistence_empty", warnings
    if not entries:
        warnings.append("persisted route stack is empty")
        return None, "persistence_empty", warnings
    return entries, "persistence", warnings


def cst_route_restore(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """进程被回收后按持久化栈恢复路由，返回键不再直接退出。"""
    scenario = normalize_scenario(_with_kwargs(scenario, kwargs))
    route = scenario.get("route") if isinstance(scenario.get("route"), Mapping) else {}
    max_depth = max(1, _as_int(route.get("max_depth"), 32))

    entries, restored_from, warnings = _route_source(scenario)
    if entries is None:
        # 持久化缺失时才退回到内存快照，并显式标注来源，避免把两者混为一谈。
        memory = route.get("memory_stack", scenario.get("memory_route_stack"))
        entries = _route_entries(memory) or []
        restored_from = "memory_fallback" if entries else "empty"

    truncated = entries[:max_depth]
    if len(entries) > max_depth:
        warnings.append(f"route stack truncated to {max_depth}")

    if not truncated:
        truncated = [{"route": "home", "name": "home", "params": {}}]
        restored_from = "root_fallback"

    stack = [dict(item) for item in truncated]
    # 栈底必须是根路由：即使持久化栈从深链页开始，返回键也能退到首页。
    if stack[0]["route"] != "home":
        stack.insert(0, {"route": "home", "name": "home", "params": {}})
        warnings.append("root route prepended")
    names = [item["route"] for item in stack]
    back_target = stack[-2]["route"] if len(stack) > 1 else None
    return {
        "scenario_id": scenario.get("scenario_id"),
        "stack": stack,
        "route_stack": names,
        "routes": names,
        "depth": len(stack),
        "restored_at_ms": 0,
        "restored_from": restored_from,
        "restored_from_persistence": restored_from == "persistence",
        "back_target": back_target,
        "back_exits_app": len(stack) <= 1,
        "back_action": "pop" if back_target is not None else "exit",
        "warnings": warnings,
        "ok": True,
    }


# ---------------------------------------------------------------------------
# 5. 可见时间：锚定首帧
# ---------------------------------------------------------------------------


def cst_visible_anchor(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """首次可见时间始终锚定首帧就绪时间，而不是闪屏展示时间。"""
    scenario = normalize_scenario(_with_kwargs(scenario, kwargs))
    timeline = _timeline(scenario)
    first_frame = timeline["first_frame_at_ms"]
    splash_shown = timeline["splash_shown_at_ms"]
    visible_at = _as_int(first_frame) if timeline["first_frame_drawn"] else None

    events = [e for e in scenario.get("events") or [] if isinstance(e, Mapping)]
    visible_events = [
        e
        for e in events
        if _event_name(e) in {"visible", "first_visible", "page_visible", "screen_visible"}
    ]
    premature = [
        e
        for e in visible_events
        if visible_at is not None and _event_at(e) < visible_at
    ]
    accepted = [
        e
        for e in visible_events
        if visible_at is not None and _event_at(e) >= visible_at
    ]
    reported_at = _event_at(accepted[0]) if accepted else None

    return {
        "scenario_id": scenario.get("scenario_id"),
        "visible_at_ms": visible_at,
        "first_visible_at_ms": visible_at,
        "anchored_to_first_frame": visible_at is not None,
        "anchor": "first_frame" if visible_at is not None else "pending",
        "first_frame_at_ms": first_frame,
        "splash_shown_at_ms": splash_shown,
        "splash_span_ms": (
            max(0, visible_at - splash_shown) if visible_at is not None else 0
        ),
        "report_at_ms": reported_at,
        "report_count": len(accepted) if visible_events else (1 if visible_at is not None else 0),
        "premature_report_count": len(premature),
        "duplicate_reports": max(0, len(accepted) - 1),
        "ok": visible_at is not None,
    }


# ---------------------------------------------------------------------------
# 6. 启动埋点：按会话去重，且不得早于首帧
# ---------------------------------------------------------------------------


def _telemetry_events(scenario: Mapping[str, Any]) -> list[dict[str, Any]]:
    # normalize_scenario 已把顶层 events 与 telemetry.events 合并进
    # scenario["events"]；只有该字段为空时才回退读取 telemetry.events。
    raw = scenario.get("events")
    if not raw:
        telemetry = (
            scenario.get("telemetry")
            if isinstance(scenario.get("telemetry"), Mapping)
            else {}
        )
        raw = telemetry.get("events") or []
    events = [copy.deepcopy(dict(e)) for e in raw if isinstance(e, Mapping)]
    events.sort(key=lambda e: (_event_at(e), str(e.get("seq", ""))))
    return events


def cst_telemetry_dedup(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """启动/首屏事件按会话去重，闪屏期间的提前上报直接丢弃。"""
    if isinstance(scenario, Sequence) and not isinstance(scenario, (str, bytes, bytearray, Mapping)):
        scenario = {"telemetry": {"events": list(scenario)}}
    scenario = normalize_scenario(_with_kwargs(scenario, kwargs))
    timeline = _timeline(scenario)
    first_frame = timeline["first_frame_at_ms"]
    anchor = _as_int(first_frame) if timeline["first_frame_drawn"] else 0
    telemetry = scenario.get("telemetry") if isinstance(scenario.get("telemetry"), Mapping) else {}
    session_id = telemetry.get("session_id") or scenario.get("session_id") or "session-default"

    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    launch_reported_at: int | None = None
    duplicate_count = 0
    premature_count = 0

    for event in _telemetry_events(scenario):
        name = _event_name(event)
        at = _event_at(event)
        event_session = str(event.get("session_id") or session_id)
        is_launch = name in LAUNCH_EVENT_NAMES
        key = str(event.get("dedup_key") or name)
        bucket = ("launch", event_session) if is_launch else (event_session, key)

        record = {
            "name": name,
            "at_ms": at,
            "session_id": event_session,
            "dedup_key": key,
        }
        if is_launch and at < anchor:
            premature_count += 1
            dropped.append(dict(record, reason="before_first_frame"))
            continue
        if bucket in seen:
            duplicate_count += 1
            dropped.append(dict(record, reason="duplicate_in_session"))
            continue
        seen.add(bucket)
        kept.append(record)
        if is_launch and launch_reported_at is None:
            launch_reported_at = at

    report_at = launch_reported_at
    if report_at is None and anchor:
        # 没有任何合格上报时，计划在首帧锚点补报一次。
        report_at = anchor
        kept.append(
            {
                "name": "first_visible",
                "at_ms": anchor,
                "session_id": session_id,
                "dedup_key": "first_visible",
                "synthetic": True,
            }
        )
    kept_launch_count = sum(
        1 for event in kept if _event_name(event) in LAUNCH_EVENT_NAMES
    )

    return {
        "scenario_id": scenario.get("scenario_id"),
        "session_id": session_id,
        "kept": kept,
        "accepted": kept,
        "dropped": dropped,
        "kept_count": len(kept),
        "dropped_count": len(dropped),
        "duplicate_count": duplicate_count,
        "premature_count": premature_count,
        "deduplicated": duplicate_count > 0 or premature_count > 0,
        "launch_reported": report_at is not None,
        "launch_report_at_ms": report_at,
        "report_at_ms": report_at,
        "report_count": kept_launch_count,
        "ok": True,
    }


# ---------------------------------------------------------------------------
# 持久化加载
# ---------------------------------------------------------------------------


def load_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载冷启动所需的持久化状态，坏数据降级而不是抛异常。"""
    if isinstance(scenario, str) and scenario and not scenario.lstrip().startswith(("{", "[")):
        try:
            with open(scenario, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            scenario = loaded
        except (OSError, ValueError):
            pass
    scenario = normalize_scenario(_with_kwargs(scenario, kwargs))
    route_result = cst_route_restore(scenario)
    storage = scenario.get("storage") if isinstance(scenario.get("storage"), Mapping) else {}
    auth_token = None
    for key in ("auth.token", "coldstart.auth_token", "token"):
        if key in storage:
            auth_token = storage.get(key)
            break
    session_id = (
        scenario.get("telemetry", {}).get("session_id")
        if isinstance(scenario.get("telemetry"), Mapping)
        else None
    )
    return {
        "scenario": scenario,
        "scenario_id": scenario.get("scenario_id"),
        "storage": dict(storage),
        "route_stack": route_result["stack"],
        "route_restore": route_result,
        "auth_token": auth_token,
        "session_id": session_id or scenario.get("session_id"),
        "loaded": True,
        "warnings": list(route_result["warnings"]),
    }


# ---------------------------------------------------------------------------
# 流水线
# ---------------------------------------------------------------------------


def build_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """把六段决策组合成一份可渲染、可校验的冷启动计划。"""
    scenario = normalize_scenario(_with_kwargs(scenario, kwargs))
    splash = cst_splash_firstframe(scenario)
    deeplink = cst_deeplink_defer(scenario)
    tokens = cst_token_singleflight(scenario)
    route = cst_route_restore(scenario)
    visible = cst_visible_anchor(scenario)
    telemetry = cst_telemetry_dedup(scenario)
    login_at = _login_completed_at(scenario, _timeline(scenario))

    components = ["splash", "auth", "deeplink", "token", "route", "telemetry"]
    return {
        "scenario_id": scenario.get("scenario_id"),
        "seed": scenario.get("seed"),
        "components": components,
        "order": components,
        "splash": splash,
        "deeplink": deeplink,
        "token": tokens,
        "route": route,
        "visible": visible,
        "telemetry": telemetry,
        "auth": {
            "login_completed_at_ms": login_at,
            "login_required": bool((scenario.get("auth") or {}).get("login_required", True)),
        },
        "first_frame_at_ms": splash["first_frame_at_ms"],
        "splash_close_at_ms": splash["close_at_ms"],
        "deeplink_deliver_at_ms": deeplink["deliver_at_ms"],
        "token_refresh_calls": tokens["refresh_calls"],
        "route_restored_from": route["restored_from"],
        "visible_at_ms": visible["visible_at_ms"],
        "launch_report_at_ms": telemetry["launch_report_at_ms"],
        "ready": True,
        "ok": True,
    }


def _is_plan(value: Any) -> bool:
    """判断入参是否已经是 build_coldstart 生成的计划。"""
    return (
        isinstance(value, Mapping)
        and isinstance(value.get("splash"), Mapping)
        and "close_at_ms" in value["splash"]
        and "deeplink" in value
        and "telemetry" in value
    )


def _plan_from(scenario: Any, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    return scenario if _is_plan(scenario) else build_coldstart(_with_kwargs(scenario, kwargs))


def _compact(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _compact(val) for key, val in value.items()}
    if isinstance(value, (list, tuple)):
        return [_compact(item) for item in value]
    return value


def render_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """根据计划生成确定性的渲染时间线。"""
    plan = _plan_from(scenario, kwargs)

    splash = plan["splash"]
    deeplink = plan["deeplink"]
    route = plan["route"]
    visible = plan["visible"]
    telemetry = plan["telemetry"]

    timeline = [
        {"at_ms": splash["shown_at_ms"], "order": 0, "action": "splash_show"},
        {"at_ms": route.get("restored_at_ms", 0), "order": 1, "action": "route_restore"},
    ]
    if splash["first_frame_at_ms"] is not None:
        timeline.append(
            {"at_ms": splash["first_frame_at_ms"], "order": 2, "action": "first_frame"}
        )
    timeline.append({"at_ms": splash["close_at_ms"], "order": 3, "action": "splash_hide"})
    if deeplink["delivered"]:
        timeline.append(
            {"at_ms": deeplink["deliver_at_ms"], "order": 4, "action": "deeplink_deliver"}
        )
    if plan["auth"]["login_completed_at_ms"] is not None:
        timeline.append(
            {
                "at_ms": plan["auth"]["login_completed_at_ms"],
                "order": 5,
                "action": "login_complete",
            }
        )
    if telemetry["launch_report_at_ms"] is not None:
        timeline.append(
            {
                "at_ms": telemetry["launch_report_at_ms"],
                "order": 6,
                "action": "telemetry_launch",
            }
        )
    timeline.sort(key=lambda item: (item["at_ms"], item["order"]))
    for index, item in enumerate(timeline):
        item["seq"] = index

    return {
        "scenario_id": plan.get("scenario_id"),
        "splash": {
            "visible_from_ms": splash["shown_at_ms"],
            "visible_until_ms": splash["close_at_ms"],
            "close_at_ms": splash["close_at_ms"],
            "first_frame_at_ms": splash["first_frame_at_ms"],
            "close_reason": splash["close_reason"],
        },
        "first_frame": {
            "at_ms": splash["first_frame_at_ms"],
            "visible_at_ms": visible["visible_at_ms"],
        },
        "deeplink": {
            "target": deeplink["target"],
            "deliver_at_ms": deeplink["deliver_at_ms"],
            "deferred": deeplink["deferred"],
            "overlay": deeplink["deliver_at_ms"] > splash["close_at_ms"],
        },
        "routes": route["stack"],
        "route_names": route["route_stack"],
        "telemetry": {
            "session_id": telemetry["session_id"],
            "report_at_ms": telemetry["launch_report_at_ms"],
        },
        "timeline": timeline,
        "frame_count": len(timeline),
        "ok": True,
    }


def validate_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验六项修复策略是否在计划中生效。"""
    plan = _plan_from(scenario, kwargs)

    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    splash = plan["splash"]
    check(
        "splash_first_frame",
        splash["closed_on_first_frame"],
        f"close={splash['close_at_ms']}ms reason={splash['close_reason']}",
    )
    deeplink = plan["deeplink"]
    check(
        "deeplink_after_login",
        not deeplink["consumed_before_login"],
        f"deliver={deeplink['deliver_at_ms']}ms login={deeplink['login_completed_at_ms']}ms",
    )
    token = plan["token"]
    check(
        "token_singleflight",
        token["refresh_calls"] <= 1,
        f"requests={token['request_count']} calls={token['refresh_calls']}",
    )
    route = plan["route"]
    check(
        "route_from_persistence",
        route["restored_from"] == "persistence",
        f"source={route['restored_from']} depth={route['depth']}",
    )
    visible = plan["visible"]
    check(
        "visible_anchor_first_frame",
        plan["splash"]["first_frame_at_ms"] is not None
        and visible["visible_at_ms"] == plan["splash"]["first_frame_at_ms"],
        f"visible={visible['visible_at_ms']}ms first_frame={plan['splash']['first_frame_at_ms']}ms",
    )
    telemetry = plan["telemetry"]
    # 提前上报与重复上报被丢弃正是修复生效的表现；这里校验的是最终保留的
    # 上报：每个会话至多一条，且不早于首帧锚点。
    anchor = plan["splash"]["first_frame_at_ms"]
    kept_launch = [
        e
        for e in telemetry.get("kept", [])
        if _event_name(e) in LAUNCH_EVENT_NAMES
        and (anchor is None or _event_at(e) >= anchor)
    ]
    kept_sessions = [e.get("session_id") for e in kept_launch]
    dedup_ok = len(kept_sessions) == len(set(kept_sessions))
    check(
        "telemetry_session_dedup",
        dedup_ok,
        f"reports={len(kept_launch)} dropped={telemetry['dropped_count']}",
    )

    errors = [c["detail"] for c in checks if not c["ok"]]
    return {
        "scenario_id": plan.get("scenario_id"),
        "valid": not errors,
        "ok": not errors,
        "checks": checks,
        "errors": errors,
        "failed": len(errors),
        "passed": len(checks) - len(errors),
        "total": len(checks),
    }


def metrics_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """汇总冷启动关键指标。"""
    plan = _plan_from(scenario, kwargs)

    splash = plan["splash"]
    deeplink = plan["deeplink"]
    token = plan["token"]
    route = plan["route"]
    visible = plan["visible"]
    telemetry = plan["telemetry"]
    metrics = {
        "time_to_first_frame_ms": splash["first_frame_at_ms"],
        "splash_held_ms": splash["held_ms"],
        "splash_overhead_ms": max(
            0, splash["close_at_ms"] - (splash["first_frame_at_ms"] or splash["close_at_ms"])
        ),
        "deeplink_delay_ms": max(0, deeplink["deliver_at_ms"] - deeplink["received_at_ms"]),
        "token_request_count": token["request_count"],
        "token_refresh_calls": token["refresh_calls"],
        "token_coalesced_count": token["coalesced_count"],
        "route_depth": route["depth"],
        "route_restored": route["restored_from_persistence"],
        "visible_at_ms": visible["visible_at_ms"],
        "launch_report_count": telemetry["report_count"],
        "telemetry_dropped_count": telemetry["dropped_count"],
    }
    return {
        "scenario_id": plan.get("scenario_id"),
        "metrics": metrics,
        "counters": metrics,
        "ok": True,
        **metrics,
    }


def audit_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """以审计视角逐条比对六类冷启动缺陷。"""
    plan = _plan_from(scenario, kwargs)
    validation = validate_coldstart(plan)
    by_name = {c["name"]: c for c in validation["checks"]}

    def finding(code: str, check_name: str, severity: str) -> dict[str, Any]:
        check = by_name.get(check_name, {"ok": False, "detail": "missing"})
        return {
            "code": code,
            "severity": severity,
            "passed": check["ok"],
            "resolved": check["ok"],
            "detail": check["detail"],
        }

    findings = [
        finding("SPLASH_FIXED_2S", "splash_first_frame", "high"),
        finding("DEEPLINK_PRELOGIN", "deeplink_after_login", "high"),
        finding("TOKEN_REFRESH_STORM", "token_singleflight", "high"),
        finding("ROUTE_MEMORY_SNAPSHOT", "route_from_persistence", "medium"),
        finding("VISIBLE_SPLASH_ANCHOR", "visible_anchor_first_frame", "medium"),
        finding("TELEMETRY_DUPLICATE", "telemetry_session_dedup", "medium"),
    ]
    failed = [f for f in findings if not f["passed"]]
    return {
        "scenario_id": plan.get("scenario_id"),
        "findings": findings,
        "passed": len(findings) - len(failed),
        "failed": len(failed),
        "total": len(findings),
        "valid": not failed,
        "ok": not failed,
        "errors": [f["code"] for f in failed],
    }


def fallback_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """首帧缺失或恢复失败时的降级路径。"""
    scenario = normalize_scenario(_with_kwargs(scenario, kwargs))
    splash = cst_splash_firstframe(scenario)
    route = cst_route_restore(scenario)
    deeplink = cst_deeplink_defer(scenario)
    telemetry = cst_telemetry_dedup(scenario)

    no_first_frame = not splash["closed_on_first_frame"]
    route_missing = not route["restored_from_persistence"]
    applied = no_first_frame or route_missing
    timeout_ms = splash["shown_at_ms"] + splash["hard_timeout_ms"]
    return {
        "scenario_id": scenario.get("scenario_id"),
        "applied": applied,
        "degraded": applied,
        "reason": "no_first_frame" if no_first_frame else ("route_missing" if route_missing else "none"),
        "splash_close_at_ms": timeout_ms if no_first_frame else splash["close_at_ms"],
        "splash_close_reason": "timeout" if no_first_frame else splash["close_reason"],
        "route_stack": (
            [{"route": "home", "name": "home", "params": {}}] if route_missing else route["stack"]
        ),
        "deeplink": {
            "target": deeplink["target"],
            "deliver_at_ms": max(deeplink["deliver_at_ms"], timeout_ms if no_first_frame else 0),
            "pending": no_first_frame or deeplink["deferred"],
        },
        "telemetry_report_at_ms": (
            telemetry["launch_report_at_ms"] if telemetry["launch_report_at_ms"] is not None else timeout_ms
        ),
        "ok": True,
    }


def _canonical(value: Any) -> str:
    return json.dumps(_compact(value), sort_keys=True, ensure_ascii=False, default=str)


def determinism_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """同一场景重复构建必须得到完全一致的计划。"""
    normalized = normalize_scenario(_with_kwargs(scenario, kwargs))
    first = build_coldstart(normalized)
    second = build_coldstart(normalized)
    first_hash = hashlib.sha256(_canonical(first).encode("utf-8")).hexdigest()
    second_hash = hashlib.sha256(_canonical(second).encode("utf-8")).hexdigest()
    return {
        "scenario_id": normalized.get("scenario_id"),
        "deterministic": first_hash == second_hash,
        "hashes": [first_hash, second_hash],
        "hash": first_hash,
        "runs": 2,
        "ok": first_hash == second_hash,
    }


def _synthetic_events(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    splash = plan["splash"]
    events.append({"type": "splash_shown", "at_ms": splash["shown_at_ms"]})
    if splash["first_frame_at_ms"] is not None:
        events.append({"type": "first_frame", "at_ms": splash["first_frame_at_ms"]})
    events.append({"type": "splash_hide", "at_ms": splash["close_at_ms"]})
    login_at = plan["auth"]["login_completed_at_ms"]
    if login_at is not None:
        events.append({"type": "login_complete", "at_ms": login_at})
    if plan["deeplink"]["delivered"]:
        events.append({"type": "deeplink_deliver", "at_ms": plan["deeplink"]["deliver_at_ms"]})
    if plan["telemetry"]["launch_report_at_ms"] is not None:
        events.append({"type": "telemetry_launch", "at_ms": plan["telemetry"]["launch_report_at_ms"]})
    # 令牌刷新合并为一次调用，事件流也只体现这一次。
    token_call = (plan["token"].get("calls") or [None])[0]
    if token_call is not None:
        events.append({"type": "token_refresh", "at_ms": token_call["start_at_ms"]})
    return events


def replay_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """按时间顺序回放事件，得到最终冷启动状态与轨迹。"""
    if isinstance(scenario, Sequence) and not isinstance(scenario, (str, bytes, bytearray, Mapping)):
        scenario = {"events": list(scenario)}
    normalized = normalize_scenario(_with_kwargs(scenario, kwargs))
    plan = build_coldstart(normalized)
    events = [
        copy.deepcopy(dict(e))
        for e in normalized.get("events") or []
        if isinstance(e, Mapping)
    ]
    lifecycle = {
        "splash_shown",
        "splash_show",
        "cold_start_begin",
        "first_frame",
        "firstframe",
        "frame_drawn",
        "splash_hide",
        "splash_hidden",
        "splash_close",
        "login_complete",
        "login_completed",
        "auth_ready",
        "auth_restored",
        "deeplink_receive",
        "deeplink_received",
        "deeplink_deliver",
        "deeplink_open",
        "route_push",
        "navigation_push",
        "route_pop",
        "navigation_pop",
        "token_refresh",
        "token_refresh_request",
        "token_request",
    }
    if not any(_event_name(e) in lifecycle for e in events):
        # 没有可回放的生命周期事件时，按计划中的关键节点生成基准轨迹。
        events = _synthetic_events(plan)
    events = [e for e in events if not e.get("synthetic")]
    for index, event in enumerate(events):
        event.setdefault("seq", index)
    events.sort(key=lambda e: (_event_at(e), str(e.get("seq"))))

    state: dict[str, Any] = {
        "splash_visible": False,
        "first_frame": False,
        "logged_in": False,
        "deeplink_pending": plan["deeplink"]["delivered"],
        "deeplink_delivered": False,
        "route_stack": [e["route"] for e in plan["route"]["stack"]],
        "token_refresh_requests": 0,
        "token_refresh_calls": 0,
        "token_refresh_inflight_until": 0,
        "launch_reported": False,
        "visible_at_ms": None,
    }
    trace: list[dict[str, Any]] = []
    for event in events:
        name = _event_name(event)
        at = _event_at(event)
        changed: dict[str, Any] = {}
        if name in {"splash_shown", "splash_show", "cold_start_begin"}:
            state["splash_visible"] = True
            changed["splash_visible"] = True
        elif name in {"first_frame", "firstframe", "frame_drawn"}:
            state["first_frame"] = True
            state["visible_at_ms"] = at
            changed["first_frame"] = True
        elif name in {"splash_hide", "splash_hidden", "splash_close"}:
            state["splash_visible"] = False
            changed["splash_visible"] = False
        elif name in {"login_complete", "login_completed", "auth_ready", "auth_restored"}:
            state["logged_in"] = True
            changed["logged_in"] = True
        elif name in {"deeplink_receive", "deeplink_received"}:
            state["deeplink_pending"] = True
            changed["deeplink_pending"] = True
        elif name in {"deeplink_deliver", "deeplink_open"}:
            state["deeplink_pending"] = False
            state["deeplink_delivered"] = True
            changed["deeplink_delivered"] = True
        elif name in {"route_push", "navigation_push"}:
            target = event.get("route") or event.get("target")
            if target and target not in state["route_stack"]:
                state["route_stack"].append(str(target))
                changed["route_stack"] = list(state["route_stack"])
        elif name in {"route_pop", "navigation_pop"}:
            if len(state["route_stack"]) > 1:
                state["route_stack"].pop()
                changed["route_stack"] = list(state["route_stack"])
        elif name in {"token_refresh", "token_refresh_request", "token_request"}:
            # 在途请求会并入当前刷新，只有空闲时才会真正发起新调用。
            cost = plan["token"]["refresh_cost_ms"]
            inflight_until = state.get("token_refresh_inflight_until", 0)
            if at >= inflight_until:
                state["token_refresh_calls"] = state.get("token_refresh_calls", 0) + 1
                changed["token_refresh_call"] = state["token_refresh_calls"]
                state["token_refresh_inflight_until"] = at + cost
            state["token_refresh_requests"] += 1
            changed["token_refresh_requests"] = state["token_refresh_requests"]
        elif name in LAUNCH_EVENT_NAMES or name in {"telemetry", "telemetry_launch"}:
            if state["first_frame"] and not state["launch_reported"]:
                state["launch_reported"] = True
                state["visible_at_ms"] = state["visible_at_ms"] if state["visible_at_ms"] is not None else at
                changed["launch_reported"] = True
        trace.append({"at_ms": at, "type": name, "changed": changed})

    final_state = dict(state)
    return {
        "scenario_id": normalized.get("scenario_id"),
        "events": events,
        "trace": trace,
        "final_state": final_state,
        "state": final_state,
        "replayed_events": len(events),
        "replayed": True,
        "ok": True,
    }
