from typing import Dict, List, Iterable, Any, Tuple, Optional
import copy
import os, re, sys
from dataclasses import dataclass, field
from ..semantics.analyzer import IRProgram, IRSync
from .yaml_emit import _dump_yaml, ensure_dir

# ----------------------------
# Property configuration for proxies and services
# ----------------------------
PROP_CONFIG = {
    "onoff": {"proxy": {"type": "input_boolean"}},
    "brightness": {
        "proxy": {"type": "input_number", "min": 0, "max": 255, "step": 1},
        "upstream": {"attr": "brightness"},
        "service": {"domain": "light", "service": "light.turn_on", "data_key": "brightness"}
    },
    "color_temp_kelvin": {
        "proxy": {"type": "input_number", "min": 2000, "max": 6500, "step": 50},
        "upstream": {"attr": "color_temp_kelvin"},
        "service": {"domain": "light", "service": "light.turn_on", "data_key": "color_temp_kelvin"}
    },
    "kelvin": {
        # Typical usable range; adjust if your bulbs differ (e.g., 2000–6500K)
        "proxy": {"type": "input_number", "min": 2000, "max": 6500, "step": 50},
        # Newer HA exposes color_temp_kelvin; we prefer that for upstream reads
        "upstream": {"attr": "color_temp_kelvin"},
        "service": {"domain": "light", "service": "light.turn_on", "data_key": "color_temp_kelvin"}
    },
    "hs_color": {
        "proxy": {"type": "input_text"},
        "upstream": {"attr": "hs_color"},
        "service": {"domain": "light", "service": "light.turn_on", "data_key": "hs_color"}
    },
    "percentage": {
        "proxy": {"type": "input_number", "min": 0, "max": 100, "step": 1},
        "upstream": {"attr": "percentage"},
        "service": {"domain": "fan", "service": "fan.set_percentage", "data_key": "percentage"}
    },
    "preset_mode": {
        "proxy": {"type": "input_text"},
        "upstream": {"attr": "preset_mode"},
        "service": {"domain": "fan", "service": "fan.set_preset_mode", "data_key": "preset_mode"}
    },
    "volume": {
        "proxy": {"type": "input_number", "min": 0, "max": 1, "step": 0.01},
        "upstream": {"attr": "volume_level"},
        "service": {"domain": "media_player", "service": "media_player.volume_set", "data_key": "volume_level"}
    },
    "mute": {
        "proxy": {"type": "input_boolean"},
        "upstream": {"attr": "is_volume_muted"},
        "service": {"domain": "media_player", "service": "media_player.volume_mute", "data_key": "is_volume_muted"}
    }
}

# ----------------------------
# Utility helpers
# ----------------------------
def _safe(name: str) -> str:
    return name.replace(".", "_")

def _pkg_slug(outdir: str) -> str:
    base = os.path.basename(os.path.abspath(outdir))
    s = re.sub(r'[^a-z0-9]+', '_', base.lower()).strip('_')
    return s or "pkg"

def _proxy_entity(sync_name: str, prop: str) -> str:
    proxy_type = PROP_CONFIG.get(prop, {}).get("proxy", {}).get("type")
    if prop == "onoff" or proxy_type == "input_boolean":
        return f"input_boolean.hassl_{_safe(sync_name)}_{prop}"
    if proxy_type == "input_number":
        return f"input_number.hassl_{_safe(sync_name)}_{prop}"
    return f"input_text.hassl_{_safe(sync_name)}_{prop}"

def _context_entity(entity: str, prop: str = None) -> str:
    if prop and prop != "onoff":
        return f"input_text.hassl_ctx_{_safe(entity)}_{prop}"
    return f"input_text.hassl_ctx_{_safe(entity)}"

def _domain(entity: str) -> str:
    return entity.split(".", 1)[0]

def _member_support_expr(entity: str, prop: str) -> str:
    """Return a runtime Jinja expression for an entity's property support.

    Home Assistant's entity domain is too coarse for lights: an on/off light,
    a dimmer, and a color bulb are all ``light.*`` entities.  Use the stable
    ``supported_color_modes`` attribute for light capabilities and fall back to
    the property's state attribute for the other supported domains.
    """
    entity_q = repr(entity)
    if prop == "onoff":
        return "true"
    if _domain(entity) == "light":
        modes = f"(state_attr({entity_q}, 'supported_color_modes') or [])"
        if prop == "brightness":
            supported = [
                "brightness", "color_temp", "hs", "xy", "rgb", "rgbw",
                "rgbww",
            ]
            return "(" + " or ".join(f"'{mode}' in {modes}" for mode in supported) + ")"
        if prop in ("color_temp_kelvin", "kelvin"):
            return f"('color_temp' in {modes})"
        if prop == "hs_color":
            supported = ["hs", "xy", "rgb", "rgbw", "rgbww"]
            return "(" + " or ".join(f"'{mode}' in {modes}" for mode in supported) + ")"
    attr = PROP_CONFIG.get(prop, {}).get("upstream", {}).get("attr", prop)
    return f"(state_attr({entity_q}, {attr!r}) is not none)"

def _sync_support_expr(sync: IRSync, prop: str, member: str) -> str:
    """Return the capability expression appropriate for a sync write/read.

    ``shared`` is group-wide: every member must support a property.  Other sync
    kinds guard the member being read or written, which also makes ``all`` safe
    for heterogeneous groups.
    """
    if prop == "onoff":
        return "true"
    members = sync.members if sync.kind == "shared" else [member]
    return "(" + " and ".join(_member_support_expr(m, prop) for m in members) + ")"

def _support_condition(sync: IRSync, prop: str, member: str) -> Dict[str, str]:
    return {
        "condition": "template",
        "value_template": "{{ " + _sync_support_expr(sync, prop, member) + " }}",
    }

def _upstream_support_condition(sync: IRSync, prop: str) -> Dict[str, str]:
    if sync.kind == "shared":
        expr = _sync_support_expr(sync, prop, sync.members[0])
    elif prop == "brightness":
        modes = "(trigger.to_state.attributes.get('supported_color_modes') or [])"
        supported = [
            "brightness", "color_temp", "hs", "xy", "rgb", "rgbw",
            "rgbww",
        ]
        expr = "(" + " or ".join(f"'{mode}' in {modes}" for mode in supported) + ")"
    elif prop in ("color_temp_kelvin", "kelvin"):
        expr = "'color_temp' in (trigger.to_state.attributes.get('supported_color_modes') or [])"
    elif prop == "hs_color":
        modes = "(trigger.to_state.attributes.get('supported_color_modes') or [])"
        supported = ["hs", "xy", "rgb", "rgbw", "rgbww"]
        expr = "(" + " or ".join(f"'{mode}' in {modes}" for mode in supported) + ")"
    else:
        attr = PROP_CONFIG.get(prop, {}).get("upstream", {}).get("attr", prop)
        expr = f"trigger.to_state.attributes.get({attr!r}) is not none"
    return {"condition": "template", "value_template": "{{ " + expr + " }}"}

def _available_condition(entity: str) -> Dict[str, str]:
    return {
        "condition": "template",
        "value_template": (
            "{{ states(" + repr(entity) + ") not in "
            "['unknown', 'unavailable'] }}"
        ),
    }

def _gate_entity_for_schedule(resolved: str, is_window: bool) -> str:
    # resolved is "pkg.name" (your analyzer already normalizes)
    pkg, name = resolved.rsplit(".", 1) if "." in resolved else ("", resolved)
    if is_window:
        return f"input_boolean.hassl_sched_{_safe(pkg)}_{_safe(name)}"
    return f"binary_sensor.hassl_schedule_{_safe(pkg)}_{_safe(name)}_active"

def _turn_service(domain: str, state_on: bool) -> str:
    if domain in ("light","switch","fan","media_player","cover"):
        return f"{domain}.turn_on" if state_on else f"{domain}.turn_off"
    return "homeassistant.turn_on" if state_on else "homeassistant.turn_off"

# ----------------------------
#   SCHEDULE HELPER EMISSION
# ----------------------------
@dataclass
class ScheduleRegistry:
    """Per-package registry to ensure each named schedule helper is emitted once."""
    pkg: str
    created: Dict[str, str] = field(default_factory=dict)   # name -> entity_id
    sensors: List[Dict] = field(default_factory=list)       # collected template sensors (for YAML)
    period_cache: Dict[Tuple[str,str], str] = field(default_factory=dict)  # (sched, key)-> entity_id
    
    def eid_for(self, name: str) -> str:
        return f"binary_sensor.hassl_schedule_{self.pkg}_{_safe(name)}_active".lower()

    def register_decl(self, name: str, clauses: List[Dict]) -> str:
        if name in self.created:
            return self.created[name]
        eid = self.eid_for(name)
        sensor_def = _emit_schedule_helper_yaml(eid, self.pkg, name, clauses)
        self.sensors.append(sensor_def)
        self.created[name] = eid
        return eid

    def has_decl(self, name: str) -> bool:
        """Return whether a legacy helper already owns the canonical sensor id."""
        return name in self.created

    # New: create/reuse a period template sensor for a schedule window
    def ensure_period_sensor(self, sched_name: str, period: Dict[str, Any] | None) -> str | None:
        if not period:
            return None
        key = (sched_name, str(period))
        if key in self.period_cache:
            return self.period_cache[key]
        # Build a compact name with hash for stability
        eid_name = f"hassl_period_{self.pkg}_{_safe(sched_name)}_{abs(hash(str(period)))%100000}"
        entity_id = f"binary_sensor.{eid_name}"
        tpl = _period_template(period)
        self.sensors.append({"name": eid_name, "unique_id": eid_name, "state": f"{{{{ {tpl} }}}}"})
        self.period_cache[key] = entity_id
        return entity_id

# ---------- NEW: window helpers (mirrors rules_min logic) ----------
def _parse_offset(off: str) -> str:
    if not off: return "00:00:00"
    m = re.fullmatch(r"([+-])(\d+)(ms|s|m|h|d)", str(off).strip())
    if not m: return "00:00:00"
    sign, n, unit = m.group(1), int(m.group(2)), m.group(3)
    seconds = {"ms": 0, "s": n, "m": n*60, "h": n*3600, "d": n*86400}[unit]
    h = seconds // 3600
    m_ = (seconds % 3600) // 60
    s = seconds % 60
    return f"{sign}{h:02d}:{m_:02d}:{s:02d}"

def _wrap_tpl(expr: str) -> str:
    """Ensure a Jinja expression is wrapped safely in {{ … }}."""
    expr = expr.strip()
    if expr.startswith("{{") and expr.endswith("}}"):
        return expr
    return "{{ " + expr + " }}"

def _clock_between_cond(hhmm_start: str, hhmm_end: str):
    # Pure expression (no {% %} / inner {{ }}), safe to embed in {{ ... }}
    ns = "now().strftime('%H:%M')"
    s  = hhmm_start
    e  = hhmm_end

    expr = (
        f"( ('{s}' < '{e}' and ({ns} >= '{s}' and {ns} < '{e}')) "
        f"or ('{s}' >= '{e}' and ({ns} >= '{s}' or {ns} < '{e}')) )"
    )
    
    return {
        "condition": "template",
        "value_template": _wrap_tpl(expr)
    }

def _sun_edge_cond(edge: str, ts: dict):
    event = ts.get("event", "sunrise")
    off = _parse_offset(ts.get("offset", "0s"))
    cond = {"condition": "sun", edge: event}
    if off and off != "00:00:00":
        cond["offset"] = off
    return cond

def _window_condition_from_specs(start_ts, end_ts):
    # clock → clock
    if isinstance(start_ts, dict) and start_ts.get("kind") == "clock" and \
       isinstance(end_ts, dict) and end_ts.get("kind") == "clock":
        s = start_ts.get("value", "00:00")
        e = end_ts.get("value", "00:00")
        return _clock_between_cond(s, e)
    # sun → sun
    if isinstance(start_ts, dict) and start_ts.get("kind") == "sun" and \
       isinstance(end_ts, dict) and end_ts.get("kind") == "sun":
        after_start = _sun_edge_cond("after", start_ts)
        before_end  = _sun_edge_cond("before", end_ts)
        wrap = (start_ts.get("event") == "sunset" and end_ts.get("event") == "sunrise")
        if wrap:
            return {"condition": "or", "conditions": [after_start, before_end]}
        return {"condition": "and", "conditions": [after_start, before_end]}
    # Mixed clock/sun windows use the same rollover-safe state expression as
    # named legacy schedules.
    return {
        "condition": "template",
        "value_template": _wrap_tpl(_time_window_expr(start_ts, end_ts)),
    }
    

def _day_selector_condition(sel: Optional[str]):
    if sel == "weekdays":
        return {"condition": "time", "weekday": ["mon","tue","wed","thu","fri"]}
    if sel == "weekends":
        return {"condition": "time", "weekday": ["sat","sun"]}
    # daily / None
    return None

def _holiday_condition(mode: Optional[str], hol_id: Optional[str]):
    if not (mode and hol_id):
        return None
    # True when today is a holiday for 'only', false when 'except'
    eid = f"binary_sensor.hassl_holiday_{hol_id}"
    return {"condition": "state", "entity_id": eid, "state": "on" if mode == "only" else "off"}

def _norm_hmode(raw: Optional[str]) -> Optional[str]:
    """Coerce analyzer-provided holiday_mode variants to {'only','except',None}."""
    if not raw:
        return None
    v = str(raw).strip().lower().replace("_", " ").replace("-", " ")
    # Accept a bunch of user/analyzer phrasings
    if any(k in v for k in ("except", "exclude", "unless", "not")):
        return "except"
    if any(k in v for k in ("only", "holiday only", "holidays only")):
        return "only"
    # Unknown → leave as-is to avoid surprising behavior
    return raw

def _trigger_for(ts: Dict[str, Any]) -> Dict[str, Any]:
    """
    Build a HA trigger for a time-spec dict:
      - {"kind":"clock","value":"HH:MM"}  -> time at HH:MM:00
      - {"kind":"sun","event":"sunrise|sunset","offset":"+15m"} -> sun trigger (with offset)
    """
    if isinstance(ts, dict) and ts.get("kind") == "clock":
        hhmm = ts.get("value", "00:00")
        at = hhmm if len(hhmm) == 8 else (hhmm + ":00" if len(hhmm) == 5 else "00:00:00")
        return {"platform": "time", "at": str(at)}
    if isinstance(ts, dict) and ts.get("kind") == "sun":
        trig = {"platform": "sun", "event": ts.get("event", "sunrise")}
        off = _parse_offset(ts.get("offset", "0s"))
        if off and off != "00:00:00":
           trig["offset"] = off
        return trig
    # Fallback: evaluate soon; maintenance automation will correct state anyway
    return {"platform": "time_pattern", "minutes": "/1"}

def _offset_seconds(offset: str) -> int:
    """Convert a HASSL sun offset to signed seconds for time-of-day templates."""
    if not offset:
        return 0
    match = re.fullmatch(r"([+-])(\d+)(ms|s|m|h|d)", str(offset).strip())
    if not match:
        return 0
    sign, amount, unit = match.group(1), int(match.group(2)), match.group(3)
    seconds = {
        "ms": 0,
        "s": amount,
        "m": amount * 60,
        "h": amount * 3600,
        "d": amount * 86400,
    }[unit]
    return seconds if sign == "+" else -seconds


def _sun_attr(event: str) -> str:
    return "next_setting" if event == "sunset" else "next_rising"


def _time_spec_seconds_expr(ts: Any) -> str:
    """Render a time spec as local seconds since midnight in Home Assistant Jinja."""
    if isinstance(ts, dict) and ts.get("kind") == "clock":
        parts = str(ts.get("value", "00:00")).split(":")
        hour = int(parts[0]) if parts and parts[0].isdigit() else 0
        minute = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        second = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        return str(hour * 3600 + minute * 60 + second)
    if isinstance(ts, dict) and ts.get("kind") == "sun":
        attr = _sun_attr(str(ts.get("event", "sunrise")))
        offset = _offset_seconds(str(ts.get("offset", "0s")))
        local_event = f"as_local(as_datetime(state_attr('sun.sun', '{attr}')))"
        return (
            f"((({local_event}.hour * 3600) + ({local_event}.minute * 60) + "
            f"{local_event}.second + {offset}) % 86400)"
        )
    return "0"


def _time_window_expr(start: Any, end: Any) -> str:
    """Build a rollover-safe state expression for a clock/sun time window."""
    now_s = "((now().hour * 3600) + (now().minute * 60) + now().second)"
    start_s = _time_spec_seconds_expr(start)
    end_s = _time_spec_seconds_expr(end)

    start_is_sun = isinstance(start, dict) and start.get("kind") == "sun"
    end_is_sun = isinstance(end, dict) and end.get("kind") == "sun"
    start_event = start.get("event") if start_is_sun else None
    end_event = end.get("event") if end_is_sun else None
    start_offset = _offset_seconds(str(start.get("offset", "0s"))) if start_is_sun else 0
    end_offset = _offset_seconds(str(end.get("offset", "0s"))) if end_is_sun else 0

    # The sun entity changes state exactly at unoffset sunrise and sunset. Using it
    # avoids comparing now() with a "next" event that rolls forward immediately.
    if start_is_sun and end_is_sun and start_offset == 0 and end_offset == 0:
        if start_event == "sunset" and end_event == "sunrise":
            return "is_state('sun.sun', 'below_horizon')"
        if start_event == "sunrise" and end_event == "sunset":
            return "is_state('sun.sun', 'above_horizon')"

    # For the common sunset-to-clock window, distinguish this evening from the
    # pre-dawn portion of the next calendar day. This makes the sunset edge exact
    # while still supporting endpoints that intentionally wrap past midnight.
    if start_event == "sunset" and start_offset == 0 and not end_is_sun:
        next_rising = "as_local(as_datetime(state_attr('sun.sun', 'next_rising'))).date()"
        evening = (
            "(is_state('sun.sun', 'below_horizon') and "
            f"{next_rising} > now().date())"
        )
        predawn = (
            "(is_state('sun.sun', 'below_horizon') and "
            f"{next_rising} == now().date())"
        )
        return (
            f"(({start_s} < {end_s} and {evening} and {now_s} < {end_s}) or "
            f"({start_s} >= {end_s} and ({evening} or ({predawn} and {now_s} < {end_s}))))"
        )

    # Compare local times of day, not the full next-event datetimes. The latter
    # advance to tomorrow at the sun edge and can therefore never become active.
    return (
        f"(({start_s} < {end_s} and ({now_s} >= {start_s} and {now_s} < {end_s})) or "
        f"({start_s} >= {end_s} and ({now_s} >= {start_s} or {now_s} < {end_s})))"
    )

def _emit_schedule_helper_yaml(entity_id: str, pkg: str, name: str, clauses: List[Dict]) -> Dict:
    """
    Build a Home Assistant template binary_sensor for a *named* schedule.
    Semantics: ON = (OR of all ENABLE windows) AND NOT (OR of all DISABLE windows)
    Supports:
      - clock windows with wrap (e.g., 22:00..06:00)
      - sun windows with optional offsets (e.g., sunrise-30m..09:30 or sunset..sunrise)
      - entity/CNAME refs (treated as on/off booleans)
    """
    enable_exprs: List[str] = []
    disable_exprs: List[str] = []

    def ts_to_expr_in_window(start: Any, end: Any) -> str:
        if isinstance(start, dict) and isinstance(end, dict):
            return _time_window_expr(start, end)
        if isinstance(start, str) and isinstance(end, str):
            return f"( is_state('{start}', 'on') and is_state('{end}', 'on') )"
        return "true"

    for c in clauses or []:
        op = (c.get("op") or "enable").lower()
        st = c.get("from")
        en = c.get("to", c.get("until"))
        if st is None and en is None:
            # degenerate clause -> true
            expr = "true"
        elif st is not None and en is not None:
            expr = ts_to_expr_in_window(st, en)
        else:
            # only 'from' or only 'to' present → treat as single-edge guard
            ts = st if st is not None else en
            if isinstance(ts, dict) and ts.get("kind") == "clock":
                hhmm = ts["value"]
                expr = f"( now().strftime('%H:%M') >= '{hhmm}' )" if st is not None else f"( now().strftime('%H:%M') <= '{hhmm}' )"
            elif isinstance(ts, dict) and ts.get("kind") == "sun":
                event_s = _time_spec_seconds_expr(ts)
                now_s = "((now().hour * 3600) + (now().minute * 60) + now().second)"
                expr = f"( {now_s} >= {event_s} )" if st is not None else f"( {now_s} <= {event_s} )"
            elif isinstance(ts, str):
                expr = f"( is_state('{ts}', 'on') )"
            else:
                expr = "true"

        if op == "enable":
            enable_exprs.append(expr)
        elif op == "disable":
            disable_exprs.append(expr)

    if not enable_exprs and not disable_exprs:
        state_tpl = "true"
    else:
        en = " or ".join(f"({e})" for e in enable_exprs) if enable_exprs else "true"
        dis = " or ".join(f"({d})" for d in disable_exprs) if disable_exprs else "false"
        state_tpl = f"( {en} ) and not ( {dis} )"

    # Template binary_sensor block (for inclusion under template: -> binary_sensor:)
    # Home Assistant expects structure:
    # template:
    #   - binary_sensor:
    #       - name: ...
    #         unique_id: ...
    #         state: "{{ ... }}"
    return {
        "name": entity_id.split(".", 1)[1],
        "unique_id": entity_id.split(".", 1)[1],
        "state": f"{{{{ {state_tpl} }}}}"
    }

# ---------- NEW: period sensor template builders ----------
def _period_template(period: Dict[str, Any]) -> str:
    """
    period is a dict of shape:
      {"kind":"months","data":{"list":[Mon,...]}} or {"kind":"months","data":{"range":[A,B]}}
      {"kind":"dates","data":{"start":"MM-DD","end":"MM-DD"}}   # can wrap year
      {"kind":"range","data":{"start":"YYYY-MM-DD","end":"YYYY-MM-DD"}}
    Returns a Jinja boolean expression.
    """
    kind = period.get("kind")
    data = period.get("data", {})
    
    if kind == "months":
        def m2n(m: str) -> int:
            order = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]
            return order.index(m)+1
        if "list" in data:
            months = [m2n(m) for m in data["list"]]
            return f"( now().month in {months} )"
        if "range" in data:
            a, b = [m2n(x) for x in data["range"]]
            return (
                f"( ({a} <= now().month <= {b}) or "
                f"  ({a} > {b} and (now().month >= {a} or now().month <= {b})) )"
            )

    if kind == "dates":
        # Compare zero-padded strings '%m-%d' (lexicographic works).
        start = data.get("start"); end = data.get("end")
        d = "now().strftime('%m-%d')"
        return (
            f"( ('{start}' <= {d} <= '{end}') or "
            f"  ('{start}' > '{end}' and ({d} >= '{start}' or {d} <= '{end}')) )"
        )
    if kind == "range":
        start = data.get("start"); end = data.get("end")
        # Keep this as a pure expression using filters.
        return (
            f"( now().date() >= '{start}'|as_datetime|date and "
            f"  now().date() <= '{end}'|as_datetime|date )"
        )
    return "true"

def _collect_named_schedules(ir: IRProgram) -> Iterable[Dict]:
    """
    Collect named schedules from IR in either object, list, or dict form.
    Accepted shapes:
      - IRProgram.schedules: list of objects with .name/.clauses
      - IRProgram.schedules: dict{name: [clauses]}
      - (fallback) ir is dict-like: ir["schedules"] in above forms
    Yields dicts like {"name": str, "clauses": list}
    """
    def yield_list(seq):
        for s in seq or []:
            if hasattr(s, "name"):
                name = getattr(s, "name", None)
                clauses = getattr(s, "clauses", []) or []
            elif isinstance(s, dict):
                name = s.get("name")
                clauses = s.get("clauses", []) or []
            else:
                name, clauses = None, []
            if name:
                yield {"name": name, "clauses": clauses}

    # Primary: IR attribute
    schedules_attr = getattr(ir, "schedules", None)
    if isinstance(schedules_attr, dict):
        for name, clauses in schedules_attr.items():
            if name:
                yield {"name": str(name), "clauses": clauses or []}
        return
    if isinstance(schedules_attr, (list, tuple)):
        yield from yield_list(schedules_attr)
        return

    # Fallback: dict-style IR
    if isinstance(ir, dict):
        sched = ir.get("schedules")
        if isinstance(sched, dict):
            for name, clauses in sched.items():
                if name:
                    yield {"name": str(name), "clauses": clauses or []}
            return
        if isinstance(sched, (list, tuple)):
            yield from yield_list(sched)
            return

    # Last resort: scan statements/raw_statements for schedule_decl dicts
    candidates = getattr(ir, "statements", None) or getattr(ir, "raw_statements", None) or []
    for s in candidates:
        if isinstance(s, dict) and s.get("type") == "schedule_decl":
            name = s.get("name")
            if name:
                yield {"name": name, "clauses": s.get("clauses", []) or []}

# ----------------------------
# Main package emission
# ----------------------------
def emit_package(ir: IRProgram, outdir: str):
    ensure_dir(outdir)

    # derive package slug early; use IR package if present
    pkg = getattr(ir, "package", None) or _pkg_slug(outdir)
    sched_reg = ScheduleRegistry(pkg)

    helpers: Dict = {"input_text": {}, "input_boolean": {}, "input_number": {}}
    scripts: Dict = {"script": {}}
    automations: List[Dict] = []

    # We no longer emit legacy YAML 'platform: workday' sections.
    # Only emit template sensors that reference UI-defined Workday entities.
    holiday_tpl_defs: List[Dict] = []
    
    # ---------- PASS 1: create named schedule helpers ONCE per (pkg, name) ----------
    for s in _collect_named_schedules(ir):
        if not s.get("name"):
            continue
        sched_reg.register_decl(s["name"], s.get("clauses", []))

    # ---------- PASS 1b: Holidays -> (template only; Workday via UI) ----------
    # ir.holidays is {"id": {...}}; we only need the id to reference UI entities.
    holidays_ir = getattr(ir, "holidays", {}) or {}
    if holidays_ir:
        for hid, h in holidays_ir.items():
            # Template: holiday = NOT(not_holiday)
            # Assumes you configured a UI Workday instance that:
            #   - has workdays = Mon..Sun
            #   - excludes = ['holiday']
            # and renamed it to: binary_sensor.hassl_<id>_not_holiday
            eid_name = f"hassl_holiday_{hid}"
            holiday_tpl_defs.append({
                "name": eid_name,
                "unique_id": eid_name,
                "state": "{{ is_state('binary_sensor.hassl_" + hid + "_not_holiday', 'off') }}"
            })
            print(
                f"[hasslc] WARNING: holiday set '{hid}' requires a Home Assistant "
                f"Workday entity named binary_sensor.hassl_{hid}_not_holiday; "
                "holiday-only schedules remain inactive until it exists",
                file=sys.stderr,
            )

    # ---------- Context helpers for entities & per-prop contexts ----------
    sync_entities = set(); entity_props = {}
    for s in ir.syncs:
        for m in s.members:
            sync_entities.add(m)
            entity_props.setdefault(m, set())
            for p in s.properties: entity_props[m].add(p.name)

    for e in sorted(sync_entities):
        helpers["input_text"][f"hassl_ctx_{_safe(e)}"] = {"name": f"HASSL Ctx {e}", "max": 64}
        for prop in sorted(entity_props[e]):
            if prop != "onoff":
                helpers["input_text"][f"hassl_ctx_{_safe(e)}_{prop}"] = {
                    "name": f"HASSL Ctx {e} {prop}", "max": 64
                }

    # ---------- Proxies ----------
    for s in ir.syncs:
        prop_names = {p.name for p in s.properties}
        if {"color_temp_kelvin", "hs_color"} <= prop_names:
            helpers["input_text"][f"hassl_{_safe(s.name)}_color_mode"] = {
                "name": f"HASSL Proxy {s.name} color mode",
                "max": 32,
            }
        for p in s.properties:
            cfg = PROP_CONFIG.get(p.name, {})
            proxy = cfg.get("proxy", {"type":"input_number","min":0,"max":255,"step":1})
            if p.name == "onoff" or proxy.get("type") == "input_boolean":
                helpers["input_boolean"][f"hassl_{_safe(s.name)}_{p.name}"] = {"name": f"HASSL Proxy {s.name} {p.name}"}
            elif proxy.get("type") == "input_text":
                helpers["input_text"][f"hassl_{_safe(s.name)}_{p.name}"] = {"name": f"HASSL Proxy {s.name} {p.name}", "max": 120}
            else:
                helpers["input_number"][f"hassl_{_safe(s.name)}_{p.name}"] = {
                    "name": f"HASSL Proxy {s.name} {p.name}", "min": proxy.get("min", 0), "max": proxy.get("max", 255),
                    "step": proxy.get("step", 1), "mode": "slider"
                }

    # ---------- Writer scripts per (sync, member, prop) ----------
    for s in ir.syncs:
        # be defensive in case props/members are empty
        if not getattr(s, "properties", None):
            continue
        if not getattr(s, "members", None):
            continue

        invert_set = set(getattr(s, "invert", []) or [])
        for p in s.properties:
            prop = getattr(p, "name", None) or (p.get("name") if isinstance(p, dict) else None)
            if not prop:
                continue

            for m in s.members:
                dom = _domain(m)
                script_key = f"hassl_write_sync_{_safe(s.name)}_{_safe(m)}_{prop}_set"

                # Always stamp the entity-wide context.  Attribute writes such as
                # light.turn_on(brightness=...) can also change on/off state, so a
                # property-only stamp is not sufficient to block feedback loops.
                # Refuse unavailable targets before stamping context or issuing
                # a service call. Attribute writers also enforce live capability
                # support as a final defense even when called outside the normal
                # upstream/downstream automations.
                seq = [_available_condition(m)]
                if prop != "onoff":
                    seq.append(_support_condition(s, prop, m))
                    if dom == "light":
                        seq.append({
                            "condition": "state",
                            "entity_id": _proxy_entity(s.name, "onoff"),
                            "state": "on",
                        })
                seq.append({
                    "service": "input_text.set_value",
                    "data": {
                        "entity_id": _context_entity(m),
                        "value": "{{ this.context.id }}"
                    }
                })
                if prop != "onoff":
                    seq.append({
                        "service": "input_text.set_value",
                        "data": {
                            "entity_id": _context_entity(m, prop),
                            "value": "{{ this.context.id }}",
                        },
                    })

                # Step 2: perform the write inside the context-stamping script so
                # the resulting state event has this script as its parent.
                if prop == "onoff":
                    inv = m in invert_set
                    seq.append({
                        "choose": [
                            {
                                "conditions": [{
                                    "condition": "template",
                                    "value_template": "{{ target_state == 'on' }}",
                                }],
                                "sequence": [{
                                    "service": _turn_service(dom, not inv),
                                    "target": {"entity_id": m},
                                }],
                            },
                            {
                                "conditions": [{
                                    "condition": "template",
                                    "value_template": "{{ target_state == 'off' }}",
                                }],
                                "sequence": [{
                                    "service": _turn_service(dom, inv),
                                    "target": {"entity_id": m},
                                }],
                            },
                        ]
                    })
                elif prop == "hs_color":
                    # value is a JSON string; HA expects a list
                    seq.append({
                        "condition": "state",
                        "entity_id": _proxy_entity(s.name, "onoff"),
                        "state": "on",
                    })
                    seq.append({
                        "service": "light.turn_on",
                        "target": {"entity_id": m},
                        "data": { "hs_color": "{{ value | from_json }}" }
                    })
                else:
                    svc = PROP_CONFIG.get(prop, {}).get("service", {})
                    service = svc.get("service", f"{dom}.turn_on")
                    data_key = svc.get("data_key", prop)
                    if dom == "light":
                        seq.append({
                            "condition": "state",
                            "entity_id": _proxy_entity(s.name, "onoff"),
                            "state": "on",
                        })
                    seq.append({
                        "service": service,
                        "target": {"entity_id": m},
                        "data": { data_key: "{{ value }}" }
                    })

                # actually register the script
                scripts["script"][script_key] = {
                    "alias": f"HASSL write (sync {s.name} → {m} {prop})",
                    "mode": "restart",
                    "sequence": seq
                }

    # ---------- Upstream automations ----------
    for s in ir.syncs:
        for p in s.properties:
            prop = p.name
            triggers = []
            conditions = []
            actions = []
            
            if prop == "onoff":
                for m in s.members:
                    # Explicit target states prevent attribute-only updates and
                    # transitions to unknown/unavailable from being interpreted
                    # as an off command for the entire sync group.
                    triggers.append({"platform": "state", "entity_id": m, "to": "on"})
                    triggers.append({"platform": "state", "entity_id": m, "to": "off"})
                    
                conditions.append({"condition": "template",
                                   "value_template": (
                                       "{% set hassl_ctx = states('input_text.hassl_ctx_' ~ "
                                       "trigger.entity_id|replace('.','_')) %} "
                                       "{{ trigger.to_state.context.id != hassl_ctx and "
                                       "trigger.to_state.context.parent_id != hassl_ctx }}"
                                   )
                                   })
                conditions.append({
                    "condition": "template",
                    "value_template": "{{ trigger.from_state.state not in ['unknown', 'unavailable'] }}",
                })
                actions = [{
                    "choose": [
                        {"conditions": [{"condition":"template","value_template":"{{ trigger.to_state.state == 'on' }}"}],
                         "sequence": [{"service":"input_boolean.turn_on","target":{"entity_id":f"input_boolean.hassl_{_safe(s.name)}_onoff"}}]
                         },
                        {"conditions": [{"condition":"template","value_template":"{{ trigger.to_state.state == 'off' }}"}],
                         "sequence": [{"service":"input_boolean.turn_off","target": {"entity_id": f"input_boolean.hassl_{_safe(s.name)}_onoff"}}]
                         }
                    ]
                }]
            else:
                cfg = PROP_CONFIG.get(prop, {})
                attr = cfg.get("upstream", {}).get("attr", prop)

                # state trigger on attribute
                for m in s.members:
                    triggers.append({"platform": "state", "entity_id": m, "attribute": attr})
                suffix = f"_{prop}" if prop != "onoff" else ""    
                conditions.append({
                    "condition":"template",
                    "value_template": (
                        "{% set entity_ctx = states('input_text.hassl_ctx_' ~ "
                        "trigger.entity_id|replace('.', '_')) %} "
                        "{% set prop_ctx = states('input_text.hassl_ctx_' ~ "
                        "trigger.entity_id|replace('.', '_') ~ '" + suffix + "') %} "
                        "{{ trigger.to_state.context.id not in [entity_ctx, prop_ctx] and "
                        "trigger.to_state.context.parent_id not in [entity_ctx, prop_ctx] }}"
                    )
                })
                conditions.append({
                    "condition": "template",
                    "value_template": "{{ trigger.from_state.state not in ['unknown', 'unavailable'] }}",
                })
                light_members = [m for m in s.members if _domain(m) == "light"]
                if light_members:
                    # A light turning off commonly updates brightness/color
                    # attributes in the same state event. Publishing those
                    # attributes would call light.turn_on downstream and undo
                    # the user's off command.
                    conditions.append({
                        "condition": "template",
                        "value_template": (
                            "{{ trigger.entity_id not in " + repr(light_members) +
                            " or trigger.to_state.state == 'on' }}"
                        ),
                    })
                conditions.append(_upstream_support_condition(s, prop))
                if prop == "color_temp_kelvin":
                    conditions.append({
                        "condition": "template",
                        "value_template": (
                            "{{ trigger.to_state.attributes.get('color_mode') == 'color_temp' "
                            "and state_attr(trigger.entity_id, 'color_temp_kelvin') is not none }}"
                        ),
                    })
                elif prop == "hs_color":
                    conditions.append({
                        "condition": "template",
                        "value_template": (
                            "{{ trigger.to_state.attributes.get('color_mode') in "
                            "['hs', 'xy', 'rgb', 'rgbw', 'rgbww'] "
                            "and state_attr(trigger.entity_id, 'hs_color') is not none }}"
                        ),
                    })
                
                ptype = PROP_CONFIG.get(prop, {}).get("proxy", {}).get("type")
                if ptype == "input_text":
                    proxy_e = f"input_text.hassl_{_safe(s.name)}_{prop}"
                elif ptype == "input_boolean":
                    proxy_e = f"input_boolean.hassl_{_safe(s.name)}_{prop}"
                else:
                    proxy_e = f"input_number.hassl_{_safe(s.name)}_{prop}"

                if prop == "mute":
                    actions = [{
                        "choose": [
                            {
                                "conditions": [{"condition":"template","value_template": f"{{{{ state_attr(trigger.entity_id, '{attr}') | bool }}}}"}],
                                "sequence": [{"service": "input_boolean.turn_on", "target": {"entity_id": proxy_e}}]
                            },
                            {
                                "conditions": [{"condition":"template","value_template": f"{{{{ not (state_attr(trigger.entity_id, '{attr}') | bool) }}}}"}],
                                "sequence": [{"service": "input_boolean.turn_off", "target": {"entity_id": proxy_e}}]
                            }
                        ]
                    }]
                elif prop == "preset_mode":
                    actions = [{"service": "input_text.set_value", "data": {"entity_id": proxy_e, "value": f"{{{{ state_attr(trigger.entity_id, '{attr}') }}}}"}}]
                elif prop == "hs_color":
                    # Store JSON so we can send a real list back later
                    actions = [{"service": "input_text.set_value", "data": {"entity_id": proxy_e, "value": f"{{{{ state_attr(trigger.entity_id, '{attr}') | to_json }}}}"}}]
                else:
                    actions = [{"service": "input_number.set_value", "data": {"entity_id": proxy_e, "value": f"{{{{ state_attr(trigger.entity_id, '{attr}') }}}}"}}]

                if prop in ("color_temp_kelvin", "hs_color"):
                    mode = "color_temp" if prop == "color_temp_kelvin" else "hs"
                    actions.insert(0, {
                        "service": "input_text.set_value",
                        "data": {
                            "entity_id": f"input_text.hassl_{_safe(s.name)}_color_mode",
                            "value": mode,
                        },
                    })
                    
            if triggers:
                automations.append({
                    "alias": f"HASSL sync {s.name} upstream {prop}",
                    "mode": "restart",
                    "trigger": triggers,
                    "condition": conditions,
                    "action": actions
                })

    # ---------- Recovery automations ----------
    # A device commonly restores its last cached state when it becomes available.
    # Treating that state as a fresh upstream change can overwrite the proxy and
    # fan the stale value out to every other member.  Instead, restore all current
    # proxy values to only the recovering member.  Non-onoff properties run first
    # because some of their services turn a device on; onoff is deliberately last.
    for s in ir.syncs:
        props = [p.name for p in s.properties]
        if "onoff" not in props:
            continue

        triggers = [
            {"platform": "state", "entity_id": m, "from": state}
            for m in s.members
            for state in ("unknown", "unavailable")
        ]
        member_choices = []
        onoff_proxy = _proxy_entity(s.name, "onoff")
        for m in s.members:
            sequence = []
            for prop in (p for p in props if p != "onoff"):
                proxy_e = _proxy_entity(s.name, prop)
                if prop == "mute":
                    value = "{{ states('%s') == 'on' }}" % proxy_e
                else:
                    value = "{{ states('%s') }}" % proxy_e
                writer_call = {
                    "service": "script.%s" % f"hassl_write_sync_{_safe(s.name)}_{_safe(m)}_{prop}_set",
                    "data": {"value": value},
                }
                recovery_conditions = [
                    _support_condition(s, prop, m),
                    {
                        "condition": "template",
                        "value_template": (
                            "{{ states('%s') not in ['unknown', 'unavailable', 'none', ''] }}"
                            % proxy_e
                        ),
                    },
                ]
                if _domain(m) == "light":
                    # Attribute services use light.turn_on. If the group is
                    # supposed to be off, applying them before the on/off
                    # writer causes a visible off/on/off flicker.
                    recovery_conditions.append({
                        "condition": "state",
                        "entity_id": onoff_proxy,
                        "state": "on",
                    })
                if prop in ("color_temp_kelvin", "hs_color"):
                    expected_mode = "color_temp" if prop == "color_temp_kelvin" else "hs"
                    recovery_conditions.append({
                        "condition": "state",
                        "entity_id": f"input_text.hassl_{_safe(s.name)}_color_mode",
                        "state": expected_mode,
                    })
                sequence.append({
                    "choose": [{
                        "conditions": recovery_conditions,
                        "sequence": [writer_call],
                    }],
                })

            proxy_e = onoff_proxy
            writer = "script.%s" % f"hassl_write_sync_{_safe(s.name)}_{_safe(m)}_onoff_set"
            sequence.append({
                "choose": [{
                    "conditions": [{
                        "condition": "template",
                        "value_template": "{{ states('%s') in ['on', 'off'] }}" % proxy_e,
                    }],
                    "sequence": [{
                        "service": writer,
                        "data": {"target_state": "{{ states('%s') }}" % proxy_e},
                    }],
                }],
            })
            member_choices.append({
                "conditions": [{
                    "condition": "template",
                    "value_template": "{{ trigger.entity_id == '%s' }}" % m,
                }],
                "sequence": sequence,
            })

        if triggers:
            automations.append({
                "alias": f"HASSL sync {s.name} recover",
                "mode": "restart",
                "trigger": triggers,
                "condition": [{
                    "condition": "template",
                    "value_template": "{{ trigger.to_state.state not in ['unknown', 'unavailable'] }}",
                }],
                "action": [{"choose": member_choices}],
            })

            # State transitions that occur while Home Assistant is starting can
            # precede automation setup and are therefore invisible to the
            # recovery triggers above. Reconcile every currently available
            # member from the restored proxies once startup completes.
            startup_actions = []
            for m, member_choice in zip(s.members, member_choices):
                startup_actions.append({
                    "choose": [{
                        "conditions": [_available_condition(m)],
                        "sequence": copy.deepcopy(member_choice["sequence"]),
                    }],
                })
            automations.append({
                "alias": f"HASSL sync {s.name} reconcile startup",
                "mode": "restart",
                "trigger": [{"platform": "homeassistant", "event": "start"}],
                "action": startup_actions,
            })

    # ---------- Downstream automations ----------
    for s in ir.syncs:
        for p in s.properties:
            prop = p.name
            if prop == "onoff":
                trigger = [{"platform":"state","entity_id": f"input_boolean.hassl_{_safe(s.name)}_onoff"}]
                actions = []
                attribute_writers = [
                    "script.%s" % f"hassl_write_sync_{_safe(s.name)}_{_safe(m)}_{other.name}_set"
                    for other in s.properties if other.name != "onoff"
                    for m in s.members if _domain(m) == "light"
                ]
                if attribute_writers:
                    # Stop light.turn_on attribute writers that may already be
                    # running before propagating off. Without this, a late
                    # brightness/color write can win the race and turn a light
                    # back on after the group was switched off.
                    actions.append({
                        "choose": [{
                            "conditions": [{
                                "condition": "state",
                                "entity_id": _proxy_entity(s.name, "onoff"),
                                "state": "off",
                            }],
                            "sequence": [{
                                "service": "script.turn_off",
                                "target": {"entity_id": attribute_writers},
                            }],
                        }],
                    })
                for m in s.members:
                    actions.append({
                        "service": "script.%s" % f"hassl_write_sync_{_safe(s.name)}_{_safe(m)}_onoff_set",
                        "data": {
                            "target_state": "{{ states('input_boolean.hassl_%s_onoff') }}" % _safe(s.name),
                        },
                    })
                automations.append({
                    "alias": f"HASSL sync {s.name} downstream onoff",
                    "mode": "restart",
                    "trigger": trigger,
                    "action": actions,
                })
            else:
                ptype = PROP_CONFIG.get(prop, {}).get("proxy", {}).get("type")
                if ptype == "input_text":
                    proxy_e = f"input_text.hassl_{_safe(s.name)}_{prop}"
                elif ptype == "input_boolean":
                    proxy_e = f"input_boolean.hassl_{_safe(s.name)}_{prop}"
                else:
                    proxy_e = f"input_number.hassl_{_safe(s.name)}_{prop}"

                trigger = [{"platform": "state","entity_id": proxy_e}]
                actions = []
                cfg = PROP_CONFIG.get(prop, {})
                attr = cfg.get("upstream", {}).get("attr", prop)

                for m in s.members:
                    if prop == "mute":
                        diff_tpl = "{{ (states('%s') == 'on') != (state_attr('%s','%s') | bool) }}" % (proxy_e, m, attr)
                        val_expr = "{{ iif(states('%s') == 'on', true, false) }}" % (proxy_e)
                    elif prop == "preset_mode":
                        diff_tpl = "{{ (states('%s') != state_attr('%s','%s') ) }}" % (proxy_e, m, attr)
                        val_expr = "{{ states('%s') }}" % (proxy_e)
                    elif prop == "hs_color":
                        # compare JSON string vs current attr rendered to JSON
                        diff_tpl = "{{ states('%s') != (state_attr('%s','%s') | to_json) }}" % (proxy_e, m, attr)
                        # pass JSON string to script; script converts with from_json
                        val_expr = "{{ states('%s') }}" % (proxy_e)
                    else:
                        diff_tpl = "{{ (states('%s') | float) != (state_attr('%s','%s') | float) }}" % (proxy_e, m, attr)
                        val_expr = "{{ states('%s') }}" % (proxy_e)

                    actions.append({
                        "choose":[
                            {
                                "conditions":[
                                    _support_condition(s, prop, m),
                                    {"condition":"template","value_template": diff_tpl},
                                ],
                                "sequence":[
                                    {"service":"script.%s" % f"hassl_write_sync_{_safe(s.name)}_{_safe(m)}_{prop}_set","data":{"value": val_expr}}
                                ]
                            }
                        ]
                    })
                downstream = {
                    "alias": f"HASSL sync {s.name} downstream {prop}",
                    "mode": "restart",
                    "trigger": trigger,
                    "action": actions,
                }
                if s.kind == "shared":
                    downstream["condition"] = [_support_condition(s, prop, s.members[0])]
                if any(_domain(m) == "light" for m in s.members):
                    downstream.setdefault("condition", []).append({
                        "condition": "state",
                        "entity_id": _proxy_entity(s.name, "onoff"),
                        "state": "on",
                    })
                if prop in ("color_temp_kelvin", "hs_color"):
                    expected_mode = "color_temp" if prop == "color_temp_kelvin" else "hs"
                    downstream.setdefault("condition", []).append({
                        "condition": "state",
                        "entity_id": f"input_text.hassl_{_safe(s.name)}_color_mode",
                        "state": expected_mode,
                    })
                automations.append(downstream)

    # ---------- New schedule windows (emit input_boolean + minute/sun maintenance automation) ----------
    # IR provides schedules_windows: { name: [ {start,end,day_selector,period,holiday_*} ] }
    sched_windows_ir = getattr(ir, "schedules_windows", {}) or {}
    per_schedule_automations: Dict[str, List[Dict]] = {}
    for sched_name, wins in sched_windows_ir.items():
        # Ensure schedule boolean exists in helpers (include pkg prefix!)
        sched_bool_key = f"hassl_sched_{_safe(pkg)}_{_safe(sched_name)}"
        helpers["input_boolean"][sched_bool_key] = {
            "name": f"HASSL Schedule {pkg}.{sched_name}"
        }
        bool_eid = f"input_boolean.{sched_bool_key}"

        # --- Back-compat: emit '_active' template mirrors that follow the input_boolean ---
        # 1) Primary mirror: binary_sensor.hassl_schedule_<pkg>_<name>_active.
        # A mixed legacy/window schedule already has a canonical legacy sensor;
        # keep that sensor and let consumers OR it with this input_boolean.
        pkg_safe = _safe(pkg)
        mirror_name = f"hassl_schedule_{pkg_safe}_{_safe(sched_name)}_active"
        if not sched_reg.has_decl(sched_name):
            sched_reg.sensors.append({
                "name": mirror_name,
                "unique_id": mirror_name,
                "state": "{{ is_state('" + bool_eid + "', 'on') }}"
            })
        # 2) Legacy alias (no pkg): binary_sensor.hassl_schedule_automations_<name>_active
        # Some existing rulegen referenced this older name; keep it as a thin mirror.
        legacy_alias = f"hassl_schedule_automations_{_safe(sched_name)}_active"
        sched_reg.sensors.append({
            "name": legacy_alias,
            "unique_id": legacy_alias,
            "state": "{{ is_state('" + bool_eid + "', 'on') }}"
        })

        # Build OR-of-windows condition bundles
        or_conditions: List[Dict[str, Any]] = []
        off_automations: List[Dict[str, Any]] = []
        need_sun_triggers = False

        for idx, w in enumerate(wins):

            ds = w.get("day_selector")
            href = w.get("holiday_ref")
            hmode = _norm_hmode(w.get("holiday_mode"))
            period = w.get("period")
            if href and hmode is None and ds in ("weekdays", "weekends"):
                hmode = "except"

            # Coerce time specs to dicts compatible with _trigger_for/_window_condition_from_specs
            raw_start = w.get("start")
            raw_end   = w.get("end")
            def _coerce(ts):
                if isinstance(ts, dict):
                    return ts
                if isinstance(ts, str):
                    v = ts.strip()
                    # accept "HH:MM" or "HH:MM:SS"
                    if len(v) == 5:   # HH:MM
                        return {"kind":"clock","value": v}
                    if len(v) == 8:   # HH:MM:SS
                        return {"kind":"clock","value": v}
                    return {"kind":"clock","value":"00:00"}
                return {"kind":"clock","value":"00:00"}
            start_ts = _coerce(raw_start)
            end_ts   = _coerce(raw_end)

            # window condition (handles clock↔sun and wrap)
            window_cond = _window_condition_from_specs(start_ts, end_ts)
            if start_ts.get("kind") == "sun" or end_ts.get("kind") == "sun":
                need_sun_triggers = True

            # day selector & holiday & period
            conds_and = [ c for c in (_day_selector_condition(ds),
                                      _holiday_condition(hmode, href),
                                      window_cond)
                          if c is not None ]
            period_eid = sched_reg.ensure_period_sensor(sched_name, period)
            if period_eid:
                conds_and.append({"condition":"state", "entity_id": period_eid, "state":"on"})
            or_conditions.append({ "condition": "and", "conditions": conds_and })

            # --- Per-window explicit ON/OFF automations (edges only) ---
            edge_conds = [ _day_selector_condition(ds), _holiday_condition(hmode, href) ]
            if period_eid:
                edge_conds.append({"condition": "state", "entity_id": period_eid, "state": "on"})
                edge_conds = [c for c in edge_conds if c]

            on_auto = {
                "alias": f"HASSL schedule {pkg}.{sched_name} on_{idx}",
                "mode": "single",
                "trigger": [ _trigger_for(start_ts) ],
                "action": [ { "service": "input_boolean.turn_on", "target": {"entity_id": bool_eid} } ]
            }
            ec = [c for c in edge_conds if c]
            if ec:
                on_auto["condition"] = copy.deepcopy(ec)
            per_schedule_automations.setdefault(sched_name, []).append(on_auto)

            off_auto = {
                "alias": f"HASSL schedule {pkg}.{sched_name} off_{idx}",
                "mode": "single",
                "trigger": [ _trigger_for(end_ts) ],
                "action": [ { "service": "input_boolean.turn_off", "target": {"entity_id": bool_eid} } ]
            }
            if ec:
                off_auto["condition"] = copy.deepcopy(ec)
            per_schedule_automations.setdefault(sched_name, []).append(off_auto)
            off_automations.append(off_auto)

        # An ending window may overlap another active window. Only lower the
        # shared schedule helper when the combined schedule is actually inactive;
        # otherwise consumers would observe a false stop/start transition.
        combined_inactive = {
            "condition": "not",
            "conditions": [{"condition": "or", "conditions": or_conditions}],
        }
        for off_auto in off_automations:
            off_auto.setdefault("condition", []).append(copy.deepcopy(combined_inactive))
            
        # Composite choose: ON when any window matches, else OFF
        choose_block = [{
            "conditions": [{ "condition": "or", "conditions": or_conditions }] if or_conditions else [{"condition":"template","value_template":"false"}],
            "sequence": [{"service": "input_boolean.turn_on", "target": {"entity_id": bool_eid}}]
        }]
        

        triggers = [
            {"platform": "time_pattern", "minutes": "/1"},
            # Re-evaluate on HA restart so the boolean is correct immediately
            {"platform": "homeassistant", "event": "start"},
        ]
        if need_sun_triggers:
            # Nudge immedately at edges so the boolean flips promptly
            triggers.extend([
                {"platform": "sun", "event": "sunrise"},
                {"platform": "sun", "event": "sunset"}
            ])

        per_schedule_automations.setdefault(sched_name, []).append({
            "alias": f"HASSL schedule {pkg}.{sched_name} maint",
            "mode": "single",
            "trigger": triggers,
            "condition": [],
            "action": [
                {"choose": choose_block,
                 "default": [{"service": "input_boolean.turn_off", "target": {"entity_id": bool_eid}}]
                }
            ]
        })

    # ---------- Write YAML ----------
    # helpers & scripts
    _dump_yaml(os.path.join(outdir, f"helpers_{pkg}.yaml"), helpers, merge=False, ensure_sections=True)
    _dump_yaml(os.path.join(outdir, f"scripts_{pkg}.yaml"), scripts, merge=False)

    # schedule helpers (template binary_sensors) once
    if sched_reg.sensors:
        _dump_yaml(
            os.path.join(outdir, f"schedules_{pkg}.yaml"),
            {"template": [{"binary_sensor": sched_reg.sensors}]},
            merge=False,
        )

    # Holidays file: emit only the template sensors; Workday instances are created via UI
    if holiday_tpl_defs:
        hol_doc: Dict[str, Any] = {}
        hol_doc["template"] = [{"binary_sensor": holiday_tpl_defs}]
        _dump_yaml(os.path.join(outdir, f"holidays_{pkg}.yaml"), hol_doc, merge=False)

    # automations per sync
    for s in ir.syncs:
        doc = [a for a in automations if a["alias"].startswith(f"HASSL sync {s.name}")]
        if doc:
            _dump_yaml(
                os.path.join(outdir, f"sync_{pkg}_{_safe(s.name)}.yaml"),
                {"automation": doc},
                merge=False,
            )

    # automations per schedule (new windows)
    for sched_name, autos in per_schedule_automations.items():
        if autos:
            _dump_yaml(
                os.path.join(outdir, f"schedule_{pkg}_{_safe(sched_name)}.yaml"),
                {"automation": autos},
                merge=False,
            )
