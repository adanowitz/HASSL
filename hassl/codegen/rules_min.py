import os, re, yaml
from pathlib import Path
from hassl.semantics import analyzer as sem_analyzer

FRIENDLY_EVENT_TYPES = {
    # Friendly HASSL gesture -> legacy integration names and HA standard names.
    "pressed": ("initial_press", "press_start"),
    "clicked": ("short_release", "press_end"),
    "held": ("long_press", "long_press_start"),
    "hold_released": ("long_release", "long_press_end"),
    "multi_pressing": ("multi_press_ongoing",),
    "multi_pressed": ("multi_press_complete", "multi_press_end"),
}

# ----------------- slug helpers -----------------
def _slug(s: str) -> str:
    return re.sub(r'[^a-z0-9]+', '_', str(s).lower()).strip('_')

def _safe_entity(e: str) -> str:
    # safe for helper entity ids (dots → underscores)
    return str(e).replace(".", "_")

def _is_button_entity(entity_id) -> bool:
    """Return whether an entity's state represents a momentary button press."""
    if not isinstance(entity_id, str) or "." not in entity_id:
        return False
    return entity_id.split(".", 1)[0] in ("button", "input_button")

def _is_event_entity(entity_id) -> bool:
    """Return whether an entity emits timestamped Home Assistant events."""
    if not isinstance(entity_id, str) or "." not in entity_id:
        return False
    return entity_id.split(".", 1)[0] == "event"

def _button_press_condition(entity_id: str) -> dict:
    """Match a real button state transition, excluding startup/attribute updates."""
    return {
        "condition": "template",
        "value_template": (
            "{{ trigger.platform == 'state' "
            f"and trigger.entity_id == '{entity_id}' "
            "and trigger.from_state is not none "
            "and trigger.to_state is not none "
            "and trigger.from_state.state != trigger.to_state.state }}"
        ),
    }

def _event_entity_condition(entity_id: str, event_type=None) -> dict:
    """Match a real event-entity emission, optionally filtering its event type."""
    event_type_check = ""
    if event_type is not None:
        event_types = event_type if isinstance(event_type, (list, tuple)) else (event_type,)
        escaped_event_types = [
            str(value).replace("\\", "\\\\").replace("'", "\\'")
            for value in event_types
        ]
        if len(escaped_event_types) == 1:
            comparison = f"== '{escaped_event_types[0]}'"
        else:
            choices = ", ".join(f"'{value}'" for value in escaped_event_types)
            comparison = f"in [{choices}]"
        event_type_check = (
            " and trigger.to_state.attributes.get('event_type') " + comparison
        )
    return {
        "condition": "template",
        "value_template": (
            "{{ trigger.platform == 'state' "
            f"and trigger.entity_id == '{entity_id}' "
            "and trigger.from_state is not none "
            "and trigger.to_state is not none "
            "and trigger.from_state.state != trigger.to_state.state"
            f"{event_type_check} }}}}"
        ),
    }

def _dedup_dicts(seq):
    """Stable de-dup for lists of small dicts (e.g., triggers)."""
    out, seen = [], set()
    for d in seq:
        key = tuple(sorted((k, str(v)) for k, v in d.items()))
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out

def _gate_entity(rule_name: str) -> str:
    # single underscores only (HA slug rules)
    slug = _slug(rule_name)
    return f"input_boolean.hassl_gate_{slug}"

def _armed_entity(rule_name: str) -> str:
    return f"input_boolean.hassl_armed_{_slug(rule_name)}"

def _rule_ctx_key(rule_name: str, entity_id: str) -> str:
    # input_text key to hold the last context for a rule → entity action
    return f"hassl_ctx_rule_{_slug(rule_name)}_{_safe_entity(entity_id)}"

def _entity_ctx_key(entity_id: str) -> str:
    # input_text key to hold the last context for a plain entity action
    return f"hassl_ctx_{_safe_entity(entity_id)}"

def _schedule_active_expr(gate_groups) -> str:
    """Build a Jinja expression: OR within each schedule, AND across schedules."""
    groups = []
    for entities in gate_groups:
        states = [f"is_state('{e}', 'on')" for e in entities if isinstance(e, str)]
        if states:
            groups.append("(" + " or ".join(states) + ")")
    return " and ".join(groups) if groups else "false"

def _not_by_condition(qual, entities, current_rule, ctx_inputs):
    """Compile a NOT_BY qualifier for state-triggered automations."""
    if not qual or not entities:
        return None

    source_rule = None
    if isinstance(qual, dict) and "rule" in qual:
        source_rule = str(qual["rule"])
    elif str(qual) == "this":
        source_rule = current_rule

    if source_rule:
        for entity_id in entities:
            ctx_inputs[_rule_ctx_key(source_rule, entity_id)] = entity_id
        prefix = f"input_text.hassl_ctx_rule_{_slug(source_rule)}_"
    else:
        for entity_id in entities:
            ctx_inputs[_entity_ctx_key(entity_id)] = entity_id
        prefix = "input_text.hassl_ctx_"

    return {
        "condition": "template",
        "value_template": (
            "{{ trigger.to_state.context.parent_id != states('"
            + prefix
            + "' ~ trigger.entity_id|replace('.','_')) }}"
        ),
    }

def _rule_context_stamp(rule_name, entity_id, ctx_inputs):
    key = _rule_ctx_key(rule_name, entity_id)
    ctx_inputs[key] = entity_id
    return {
        "service": "input_text.set_value",
        "data": {
            "entity_id": f"input_text.{key}",
            "value": "{{ this.context.id }}",
        },
    }

def _schedule_sensor(name: str, pkg: str) -> str:
    """
    Match the entity_id that package.py's ScheduleRegistry emits:
      binary_sensor.hassl_schedule_{pkg}_{name}_active
    NOTE: 'name' here is the *base* schedule name (without package prefix).
    """
    base = str(name).split(".")[-1]
    return f"binary_sensor.hassl_schedule_{_slug(pkg)}_{_slug(base)}_active"

def _alias_map(ir: dict) -> dict:
    """Return aliases already resolved for this package by the analyzer.

    Pulling every alias from the global export table lets unrelated packages
    overwrite common names such as ``light`` and ``motion`` during a whole-home
    build. Imported aliases are already present in the package IR.
    """
    return dict(ir.get("aliases", {}) or {})

def _resolve_name(name: str, aliases: dict) -> str:
    """Return resolved entity_id if 'name' is an alias, else the original string."""
    return aliases.get(str(name), str(name))

def _resolve_expr_aliases(node, aliases: dict):
    """
    Walk the analyzer expr tree and replace bare alias tokens with entity_ids
    so triggers/conditions are built against real entities.
    """
    if isinstance(node, dict) and "op" in node:
        op = node["op"]
        if op in ("and", "or"):
            return {
                "op": op,
                "left": _resolve_expr_aliases(node["left"], aliases),
                "right": _resolve_expr_aliases(node["right"], aliases),
            }
        if op == "not":
            return {"op": "not", "value": _resolve_expr_aliases(node["value"], aliases)}
        # binary compare
        left = _resolve_expr_aliases(node.get("left"), aliases)
        right = _resolve_expr_aliases(node.get("right"), aliases)
        return {"op": op, "left": left, "right": right}
    if isinstance(node, str):
        # If it isn't already an entity_id (no dot) and matches an alias, swap it
        if "." not in node and node in aliases:
            return aliases[node]
        return node
    if isinstance(node, list):
        return [_resolve_expr_aliases(x, aliases) for x in node]
    return node

def _pkg_slug(outdir: str) -> str:
    base = os.path.basename(os.path.abspath(outdir))
    s = re.sub(r'[^a-z0-9]+', '_', base.lower()).strip('_')
    return s or "pkg"

def _ctx_key_and_entity(entity_id: str, attr: str | None = None):
    """
    Build the input_text key (without domain), its full entity_id, and a
    nice display label for stamping the parent context id used by NOT_BY
    guards.
    """
    if attr:
        key = f"hassl_ctx_{_safe_entity(entity_id)}_{attr}"
        label = f"{entity_id} {attr}"
    else:
        key = f"hassl_ctx_{_safe_entity(entity_id)}"
        label = f"{entity_id}"
    return key, f"input_text.{key}", label

# ----------------- utilities -----------------
def _entity_ids_in_expr(expr):
    ids = set()
    if isinstance(expr, dict):
        for _, v in expr.items():
            ids.update(_entity_ids_in_expr(v))
    elif isinstance(expr, list):
        for v in expr:
            ids.update(_entity_ids_in_expr(v))
    elif isinstance(expr, str):
        if "." in expr and all(part for part in expr.split(".")):
            ids.add(expr)
    return ids

def _dur_to_hms(s):
    s = str(s).strip()
    m = re.fullmatch(r"(\d+)(ms|s|m|h|d)", s)
    if not m:
        return "00:00:00"
    n = int(m.group(1)); unit = m.group(2)
    seconds = {"ms": 0, "s": n, "m": n*60, "h": n*3600, "d": n*86400}[unit]
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"

def _kelvin_to_mireds(k):
    """Convert Kelvin → mireds (rounded, clamped >=1)."""
    try:
        v = float(k)
        if v <= 0:
            return 153  # safe-ish default (~6500K) if bad input
        m = int(round(1000000.0 / v))
        return m if m >= 1 else 1
    except Exception:
        return 153

def _expr_to_template(node):
    def j(n):
        if isinstance(n, dict) and "op" in n:
            op = n["op"]
            if op == "not":
                return f"(not {j(n['value'])})"
            if op == "and":
                return f"(({j(n['left'])}) and ({j(n['right'])}))"
            if op == "or":
                return f"(({j(n['left'])}) or ({j(n['right'])}))"
            left = n.get("left"); right = n.get("right")
            if isinstance(left, str) and "." in left:
                l = f"states('{left}')"
            else:
                l = repr(left)
            if isinstance(right, str) and right in ("on", "off"):
                if n["op"] == "==":
                    return f"(is_state('{left}','{right}'))"
                if n["op"] == "!=":
                    return f"(not is_state('{left}','{right}'))"
            if isinstance(right, (int, float)):
                if isinstance(left, str) and "." in left:
                    l = f"({l}|float(0))"
                    r = f"{right}"
                    return f"({l} {op} {r})"
            r = repr(right)
            return f"({l} {op} {r})"
        if isinstance(n, str) and "." in n:
            return f"(is_state('{n}','on'))"
        if isinstance(n, (int, float)):
            return f"({n} != 0)"
        return "(true)"
    return "{{ " + j(node) + " }}"

def _condition_to_ha(cond):
    def cv(node):
        if isinstance(node, dict) and "op" in node:
            op = node["op"]
            if op in ("and", "or"):
                key = "and" if op == "and" else "or"
                return {"condition": key, "conditions": [cv(node["left"]), cv(node["right"])]}
            if op == "not":
                return {"condition": "not", "conditions": [cv(node["value"])]}
            left = node.get("left"); right = node.get("right")
            if op == "event_is":
                if not _is_event_entity(left):
                    raise ValueError("HASSL: 'is <gesture>' requires an event.* entity")
                event_types = FRIENDLY_EVENT_TYPES.get(str(right), (str(right),))
                return _event_entity_condition(left, event_types)
            if op == "==" and _is_event_entity(left) and isinstance(right, str):
                return _event_entity_condition(left, right)
            if op == "==":
                eid = left if isinstance(left, str) else str(left)
                val = right
                if isinstance(val, str) and val in ("on", "off"):
                    return {"condition": "state", "entity_id": eid, "state": val}
                else:
                    return {"condition": "template", "value_template": f"{{{{ states('{eid}')|float(0) == {val} }}}}"}
            if op in ("<", ">", "<=", ">="):
                eid = left if isinstance(left, str) else str(left)
                return {"condition": "template", "value_template": f"{{{{ states('{eid}')|float(0) {op} {right} }}}}"}
        if _is_button_entity(node):
            # Button entities expose the time of their latest press as state;
            # they are events, not persistent on/off values.  Restrict the
            # condition to the button that actually triggered this run.
            return _button_press_condition(node)
        if _is_event_entity(node):
            # Event entities also store the time of their latest emission as
            # state. A bare event operand matches each real emission; compare
            # it to an event type to select one specific interaction.
            return _event_entity_condition(node)
        if isinstance(node, str) and "." in node:
            return {"condition": "state", "entity_id": node, "state": "on"}
        return {"condition": "template", "value_template": "true"}
    expr = cond.get("expr", cond)
    return cv(expr)


# ----------------- schedule → conditions -----------------
def _parse_offset(off: str) -> str:
    """Convert +15m / -10s / +2h to +/-HH:MM:SS string for HA sun offset"""
    if not off: return "00:00:00"
    m = re.fullmatch(r"([+-])(\d+)(ms|s|m|h|d)", str(off).strip())
    if not m: return "00:00:00"
    sign, n, unit = m.group(1), int(m.group(2)), m.group(3)
    seconds = {"ms": 0, "s": n, "m": n*60, "h": n*3600, "d": n*86400}[unit]
    h = seconds // 3600
    m_ = (seconds % 3600) // 60
    s = seconds % 60
    return f"{sign}{h:02d}:{m_:02d}:{s:02d}"


def _offset_seconds_value(offset: str) -> int:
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


def _time_spec_seconds_expr(ts: dict) -> str:
    if ts.get("kind") == "clock":
        parts = str(ts.get("value", "00:00")).split(":")
        hour = int(parts[0]) if parts and parts[0].isdigit() else 0
        minute = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        second = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        return str(hour * 3600 + minute * 60 + second)
    event = str(ts.get("event", "sunrise"))
    attr = "next_setting" if event == "sunset" else "next_rising"
    offset = _offset_seconds_value(str(ts.get("offset", "0s")))
    local_event = f"as_local(as_datetime(state_attr('sun.sun', '{attr}')))"
    return (
        f"((({local_event}.hour * 3600) + ({local_event}.minute * 60) + "
        f"{local_event}.second + {offset}) % 86400)"
    )


def _mixed_time_window_expr(start_ts: dict, end_ts: dict) -> str:
    now_s = "((now().hour * 3600) + (now().minute * 60) + now().second)"
    start_s = _time_spec_seconds_expr(start_ts)
    end_s = _time_spec_seconds_expr(end_ts)
    start_event = start_ts.get("event") if start_ts.get("kind") == "sun" else None
    start_offset = _offset_seconds_value(str(start_ts.get("offset", "0s")))

    if start_event == "sunset" and start_offset == 0 and end_ts.get("kind") == "clock":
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

    return (
        f"(({start_s} < {end_s} and ({now_s} >= {start_s} and {now_s} < {end_s})) or "
        f"({start_s} >= {end_s} and ({now_s} >= {start_s} or {now_s} < {end_s})))"
    )

def _timed_rule_trigger(time_spec) -> dict:
    """Compile a clock or sun time specification into a native HA trigger."""
    if isinstance(time_spec, dict) and time_spec.get("kind") == "clock":
        time_spec = time_spec.get("value")

    if isinstance(time_spec, dict) and time_spec.get("kind") == "sun":
        event = str(time_spec.get("event", "")).lower()
        if event not in ("sunrise", "sunset"):
            raise ValueError(f"HASSL: unsupported sun event '{event}'")
        trigger = {"platform": "sun", "event": event}
        offset = _parse_offset(time_spec.get("offset", "0s"))
        if offset != "00:00:00":
            trigger["offset"] = offset
        return trigger

    raw = str(time_spec).strip()
    if re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", raw):
        return {"platform": "time", "at": f"{raw}:00"}

    sun_match = re.fullmatch(r"(sunrise|sunset)([+-]\d+(?:ms|s|m|h|d))?", raw)
    if sun_match:
        trigger = {"platform": "sun", "event": sun_match.group(1)}
        if sun_match.group(2):
            trigger["offset"] = _parse_offset(sun_match.group(2))
        return trigger

    raise ValueError(
        f"HASSL: invalid timed rule value '{raw}'; expected HH:MM, sunrise, or sunset"
    )

def _clock_between_cond(hhmm_start: str, hhmm_end: str):
    """
    Build a HA template condition that is true when current time (HH:MM) is within [start, end),
    correctly handling wrap-past-midnight (e.g., 22:00..06:00).
    """
    return {
        "condition": "template",
        "value_template": (
            "{% set now_s = now().strftime('%H:%M') %}"
            f"{{% set s = '{hhmm_start}' %}}{{% set e = '{hhmm_end}' %}}"
            "{{ (s < e and (now_s >= s and now_s < e)) "
            "or (s >= e and (now_s >= s or now_s < e)) }}"
        )
    }

def _sun_edge_cond(edge: str, ts: dict):
    """
    Build a HA 'sun' condition edge ('after' or 'before') from a sun time_spec dict.
    """
    event = ts.get("event", "sunrise")
    off = _parse_offset(ts.get("offset", "0s"))
    cond = {"condition": "sun", edge: event}
    if off and off != "00:00:00":
        cond["offset"] = off
    return cond

def _window_condition_from_specs(start_ts, end_ts):
    """
    Return a HA condition dict that is true when 'now' is inside the window [start, end),
    supporting clock and sun specs, including wrap across midnight.
    Mixed (clock ↔ sun) windows fall back to a simple minute template using next events.
    """
    # Clock → Clock
    if isinstance(start_ts, dict) and start_ts.get("kind") == "clock" and \
       isinstance(end_ts, dict) and end_ts.get("kind") == "clock":
        s = start_ts.get("value", "00:00")
        e = end_ts.get("value", "00:00")
        return _clock_between_cond(s, e)

    # Sun → Sun
    if isinstance(start_ts, dict) and start_ts.get("kind") == "sun" and \
       isinstance(end_ts, dict) and end_ts.get("kind") == "sun":
        # If the window wraps overnight (e.g., sunset..sunrise), we use OR(after start, before end)
        # Otherwise AND(after start, before end)
        after_start = _sun_edge_cond("after", start_ts)
        before_end  = _sun_edge_cond("before", end_ts)
        wrap = (start_ts.get("event") == "sunset" and end_ts.get("event") == "sunrise")
        if wrap:
            return {"condition": "or", "conditions": [after_start, before_end]}
        return {"condition": "and", "conditions": [after_start, before_end]}

    # Mixed (clock ↔ sun) → compare local time-of-day. Do not compare now()
    # with the full next solar event, because that event rolls forward immediately.
    return {
        "condition": "template",
        "value_template": "{{ " + _mixed_time_window_expr(start_ts, end_ts) + " }}",
    }

def _schedule_clause_to_condition(clause: dict):
    """
    Convert a single inline schedule clause to a HA condition.
    enable  from A to B  -> within window(A,B)
    disable from A to B  -> NOT within window(A,B)
    """
    op = (clause.get("op") or "enable").lower()
    start_ts = clause.get("from")
    end_ts = clause.get("to", clause.get("until"))
    base = _window_condition_from_specs(start_ts, end_ts) if (start_ts and end_ts) else {"condition":"template","value_template":"true"}
    if op == "disable":
        return {"condition": "not", "conditions": [base]}
    return base

def _collect_schedules(ir: dict):
    """
    Return:
      declared: dict name -> list[clause]
      inline_by_rule: dict rule_name -> list[clause]
      use_by_rule: dict rule_name -> list[name]
    NOTE: matches analyzer that emits:
      ir["schedules"]               == dict{name: [clauses]}
      rule["schedule_uses"]         == list[str]
      rule["schedules_inline"]      == list[clause dict]
    """
    declared = {}
    inline_by_rule = {}
    use_by_rule = {}

    # top-level declared schedules (legacy clauses)
    schedules_obj = ir.get("schedules") or {}
    if isinstance(schedules_obj, dict):
        declared = {str(k): (v or []) for k, v in schedules_obj.items()}
    # include window schedules as declared (no legacy clauses, but valid names)
    windows_obj = ir.get("schedules_windows") or {}
    if isinstance(windows_obj, dict):
        for k in windows_obj.keys():
            declared.setdefault(str(k), [])

    # per-rule data
    for rule in ir.get("rules", []):
        rname = rule.get("name")
        if not rname: 
            continue
        if "schedule_uses" in rule and isinstance(rule["schedule_uses"], list):
            use_by_rule[rname] = [str(n) for n in rule["schedule_uses"]]
        if "schedules_inline" in rule and isinstance(rule["schedules_inline"], list):
            inline_by_rule[rname] = [c for c in rule["schedules_inline"] if isinstance(c, dict)]

    return declared, inline_by_rule, use_by_rule


# ----------------- main generate -----------------
def generate_rules(ir, outdir, package_slug=None):
    # Always build outputs, even if there are no rules (schedules may still exist)
    rules = ir.get("rules", []) or []
    Path(outdir).mkdir(parents=True, exist_ok=True)

    bundled = []
    # collect helper keys we must ensure exist
    ctx_inputs = {}

    # The CLI supplies a source-package namespace when multiple packages share
    # one flat output directory. Direct callers retain outdir-based naming.
    pkg = _slug(package_slug) if package_slug else _pkg_slug(outdir)

    # --- schedules collection ---
    declared_schedules, inline_by_rule, use_by_rule = _collect_schedules(ir)

    # --- alias resolution map (local + imported public aliases) ---
    aliases = _alias_map(ir)

    if os.getenv("HASSL_DEBUG"):
        print("HASSL aliases:", aliases)  # should include {'master_lights': 'light....', 'master_stands': 'light....'}
        
    # Build exported schedules map from GLOBAL_EXPORTS: base_name -> declaring_pkg
    
    exported_sched_pkgs = {}
    for (pkg_name, kind, sched_name), obj in getattr(sem_analyzer, "GLOBAL_EXPORTS", {}).items():
        if kind == "schedule":
            exported_sched_pkgs[str(sched_name)] = str(pkg_name)

    # --- validation: every 'schedule use <name>' must be declared locally OR exported by imports ---
    declared_base_names = {str(nm).split(".")[-1] for nm in (declared_schedules.keys() if declared_schedules else [])}
    for rule in ir.get("rules", []) or []:
        rname = rule.get("name", "<unnamed>")
        for nm in (use_by_rule.get(rname, []) or []):
            base = str(nm).split(".")[-1]
            if base not in declared_base_names and (base not in exported_sched_pkgs):
                raise ValueError(
                    "HASSL: schedule reference not found. "
                    f"Rule '{rname}' uses schedule '{nm}', but no schedule named '{base}' "
                    "was declared in this package.\n\n"
                    "Declare it with:\n"
                    f"  schedule {base}:\n"
                    "    enable from <start> to <end>;\n\n"
                    "Or ensure the schedule is declared in the same package.\n"
                )

    # NOTE: No helper creation here — package.py owns schedule sensors.

    # ---- build automations (rules) ----
    for rule in rules:
        rname = rule["name"]
        gate = _gate_entity(rname)

        # Build per-schedule gate conditions.
         # For each referenced schedule, OR together its possible gate entities
         # (e.g., input_boolean.hassl_sched_* OR binary_sensor.hassl_schedule_*_active).
        schedule_gate_conditions = []
        effective_gate_groups = []
 
        rule_gates = list(rule.get("schedule_gates") or []) if isinstance(rule, dict) else []
        used_names = list(use_by_rule.get(rname, []) or [])
 
        if rule_gates:
            for g in rule_gates:
                ents = [e for e in (g.get("entities") or []) if isinstance(e, str)]
                if not ents:
                    continue
                effective_gate_groups.append(ents)
                if len(ents) == 1:
                    schedule_gate_conditions.append({
                        "condition": "state",
                        "entity_id": ents[0],
                        "state": "on"
                    })
                else:
                    schedule_gate_conditions.append({
                        "condition": "or",
                        "conditions": [
                            {"condition": "state", "entity_id": e, "state": "on"}
                            for e in ents
                        ]
                    })
        else:
            # Legacy fallback: only the template binary_sensor is known.
            for nm in used_names:
                base = str(nm).split(".")[-1]
                decl_pkg = exported_sched_pkgs.get(base, pkg)
                fallback_entity = _schedule_sensor(base, decl_pkg)
                effective_gate_groups.append([fallback_entity])
                schedule_gate_conditions.append({
                    "condition": "state",
                    "entity_id": fallback_entity,
                    "state": "on"
                })

        # 2) inline schedule clauses → compile directly to HA conditions (no helpers)
        inline_clauses = inline_by_rule.get(rname, []) or []
        inline_schedule_conditions = []
        for cl in inline_clauses:
            if isinstance(cl, dict) and cl.get("type") == "schedule_clause":
                inline_schedule_conditions.append(_schedule_clause_to_condition(cl))

        arm_when = rule.get("arm_when") if isinstance(rule, dict) else None
        armed_eid = _armed_entity(rname)
        if arm_when:
            arm_expr = _resolve_expr_aliases(arm_when.get("expr", {}), aliases)
            arm_entities = sorted(_entity_ids_in_expr(arm_expr))
            if not arm_entities:
                raise ValueError(f"HASSL: rule '{rname}' arm condition must reference an entity")

            arm_triggers = [{"platform": "state", "entity_id": e} for e in arm_entities]
            if (
                isinstance(arm_expr, dict)
                and arm_expr.get("op") == "=="
                and arm_expr.get("left") in arm_entities
                and arm_expr.get("right") in ("on", "off")
            ):
                arm_triggers = [{
                    "platform": "state",
                    "entity_id": arm_expr["left"],
                    "to": arm_expr["right"],
                }]

            arm_qual = _not_by_condition(
                arm_when.get("not_by"), arm_entities, rname, ctx_inputs
            )
            arm_conditions = [
                {"condition": "state", "entity_id": gate, "state": "on"},
                *schedule_gate_conditions,
                _condition_to_ha({"expr": arm_expr}),
            ]
            if arm_qual:
                arm_conditions.append(arm_qual)

            bundled.append({
                "id": f"{_slug(rname)}__arm",
                "alias": f"HASSL {rname} arm",
                "mode": "restart",
                "trigger": arm_triggers,
                "condition": arm_conditions,
                "action": [{
                    "service": "input_boolean.turn_on",
                    "target": {"entity_id": armed_eid},
                }],
            })

            active_expr = _schedule_active_expr(effective_gate_groups)
            inactive_template = "{{ not (" + active_expr + ") }}"
            bundled.append({
                "id": f"{_slug(rname)}__disarm",
                "alias": f"HASSL {rname} disarm",
                "mode": "restart",
                "trigger": [{
                    "platform": "template",
                    "value_template": inactive_template,
                }],
                "action": [{
                    "service": "input_boolean.turn_off",
                    "target": {"entity_id": armed_eid},
                }],
            })

        # Now process each 'if' clause
        for idx, clause in enumerate(rule["clauses"]):
            # A clause is condition-driven or a native clock/sun trigger.
            cname = f"{_slug(rname)}__{idx+1}"
            actions = clause["actions"]
            schedule_transition = None
            if clause.get("type") == "at":
                entities = []
                at_spec = clause.get("time")
                if isinstance(at_spec, dict) and at_spec.get("kind") == "schedule":
                    schedule_transition = str(at_spec.get("event", "")).lower()
                    if schedule_transition not in ("start", "stop"):
                        raise ValueError(
                            f"HASSL: invalid schedule transition '{schedule_transition}'"
                        )
                    active_expr = _schedule_active_expr(effective_gate_groups)
                    transition_expr = (
                        active_expr
                        if schedule_transition == "start"
                        else f"not ({active_expr})"
                    )
                    transition_template = "{{ " + transition_expr + " }}"
                    triggers = [
                        {
                            "platform": "template",
                            "value_template": transition_template,
                        },
                        {"platform": "homeassistant", "event": "start"},
                        {
                            "platform": "state",
                            "entity_id": gate,
                            "to": "on",
                        },
                    ]
                else:
                    triggers = [_timed_rule_trigger(at_spec)]
                cond_ha = None
                qual_cond = None
            else:
                expr0 = clause["condition"].get("expr", {})
                # resolve aliases inside the boolean expression
                expr = _resolve_expr_aliases(expr0, aliases)
                entities = sorted(_entity_ids_in_expr(expr))
                triggers = [
                    {"platform": "state", "entity_id": e} for e in entities
                ] or [{"platform": "time", "at": "00:00:00"}]
                triggers = _dedup_dicts(triggers)
                # rebuild condition dict with resolved expr
                cond_in = dict(clause["condition"])
                cond_in["expr"] = expr
                cond_ha = _condition_to_ha(cond_in)
                qual = clause.get("condition", {}).get("not_by")
                qual_cond = _not_by_condition(qual, entities, rname, ctx_inputs)
            gate_cond = {"condition": "state", "entity_id": gate, "state": "on"}

            # schedule gate conditions (all must be satisfied);
            # each item in schedule_gate_conditions is already either a state check
            # or an OR of multiple state checks for a single schedule.
            if schedule_transition == "start":
                sched_conds = [{
                    "condition": "template",
                    "value_template": "{{ " + _schedule_active_expr(effective_gate_groups) + " }}",
                }]
            elif schedule_transition == "stop":
                sched_conds = [{
                    "condition": "template",
                    "value_template": (
                        "{{ not (" + _schedule_active_expr(effective_gate_groups) + ") }}"
                    ),
                }]
            else:
                sched_conds = list(schedule_gate_conditions)
                if inline_schedule_conditions:
                    sched_conds.extend(inline_schedule_conditions)

            act_list = []
            merged_attr_indexes = set()
            for action_index, act in enumerate(actions):
                if action_index in merged_attr_indexes:
                    continue
                if act["type"] == "assign":
                    eid = _resolve_name(act["target"], aliases)
                    service = "turn_on" if act["state"] == "on" else "turn_off"

                    # A light should receive its initial on-state, brightness, and
                    # color mode together. Sending a bare turn_on first restores
                    # the previous mode (often RGB) and separate follow-up calls
                    # can be delayed or reordered by the integration.
                    light_data = {}
                    merged_attrs = []
                    if act["state"] == "on" and str(eid).startswith("light."):
                        for next_index in range(action_index + 1, len(actions)):
                            next_act = actions[next_index]
                            if next_act.get("type") != "attr_assign":
                                break
                            next_eid = _resolve_name(next_act["entity"], aliases)
                            if next_eid != eid or next_act.get("attr") not in ("brightness", "kelvin"):
                                break
                            attr = next_act["attr"]
                            data_key = "color_temp_kelvin" if attr == "kelvin" else attr
                            light_data[data_key] = next_act["value"]
                            merged_attrs.append(next_act)
                            merged_attr_indexes.add(next_index)

                    # stamp parent context so NOT_BY can ignore our own writes
                    _k, _e, _label = _ctx_key_and_entity(eid, None)
                    ctx_inputs[_k] = _label
                    act_list.append({
                        "service": "input_text.set_value",
                        "data": {"entity_id": _e, "value": "{{ this.context.id }}"}
                    })
                    act_list.append(_rule_context_stamp(rname, eid, ctx_inputs))
                    for merged_attr in merged_attrs:
                        attr = merged_attr["attr"]
                        _k, _e, _label = _ctx_key_and_entity(eid, attr)
                        ctx_inputs[_k] = _label
                        act_list.append({
                            "service": "input_text.set_value",
                            "data": {"entity_id": _e, "value": "{{ this.context.id }}"}
                        })
                    if light_data:
                        act_list.append({
                            "service": "light.turn_on",
                            "target": {"entity_id": eid},
                            "data": light_data,
                        })
                    else:
                        act_list.append({"service": f"homeassistant.{service}", "target": {"entity_id": eid}})
                elif act["type"] == "attr_assign":
                    eid = _resolve_name(act["entity"], aliases); attr = act["attr"]; val = act["value"]
                    if attr in ("brightness", "kelvin") and str(eid).startswith("light."):
                        light_data = {}
                        merged_attrs = []
                        for next_index in range(action_index, len(actions)):
                            next_act = actions[next_index]
                            if next_act.get("type") != "attr_assign":
                                break
                            next_eid = _resolve_name(next_act["entity"], aliases)
                            if next_eid != eid or next_act.get("attr") not in ("brightness", "kelvin"):
                                break
                            next_attr = next_act["attr"]
                            data_key = "color_temp_kelvin" if next_attr == "kelvin" else next_attr
                            light_data[data_key] = next_act["value"]
                            merged_attrs.append(next_act)
                            if next_index != action_index:
                                merged_attr_indexes.add(next_index)
                        for merged_attr in merged_attrs:
                            _k, _e, _label = _ctx_key_and_entity(eid, merged_attr["attr"])
                            ctx_inputs[_k] = _label
                            act_list.append({
                                "service": "input_text.set_value",
                                "data": {"entity_id": _e, "value": "{{ this.context.id }}"}
                            })
                        act_list.append({
                            "service": "light.turn_on",
                            "target": {"entity_id": eid},
                            "data": light_data,
                        })
                    else:
                        # stamp parent context (attr-specific)
                        _k, _e, _label = _ctx_key_and_entity(eid, attr)
                        ctx_inputs[_k] = _label
                        act_list.append({
                            "service": "input_text.set_value",
                            "data": {"entity_id": _e, "value": "{{ this.context.id }}"}
                        })
                        act_list.append({"service": "homeassistant.turn_on", "target": {"entity_id": eid}, "data": {attr: val}})
                elif act["type"] == "wait":
                    cond_expr = act["condition"].get("expr", act["condition"])
                    vt = _expr_to_template(_resolve_expr_aliases(cond_expr, aliases))
                    vt_expr = vt.removeprefix("{{").removesuffix("}}").strip()
                    # Wait-for-trigger misses a condition that became true before
                    # the wait began. This repeat handles an already-true condition
                    # and restarts the timer whenever it becomes false.
                    act_list.append({
                        "repeat": {
                            "sequence": [
                                {"wait_template": vt},
                                {
                                    "wait_template": "{{ not (" + vt_expr + ") }}",
                                    "timeout": _dur_to_hms(act["for"]),
                                    "continue_on_timeout": True,
                                },
                            ],
                            "until": [{
                                "condition": "template",
                                "value_template": "{{ not wait.completed }}",
                            }],
                        }
                    })
                    inner = act["then"]
                    if inner["type"] == "assign":
                        eid = _resolve_name(inner["target"], aliases)
                        service = "turn_on" if inner["state"] == "on" else "turn_off"
                        # stamp parent context for the inner action
                        _k, _e, _label = _ctx_key_and_entity(eid, None)
                        ctx_inputs[_k] = _label
                        act_list.append({
                            "service": "input_text.set_value",
                            "data": {"entity_id": _e, "value": "{{ this.context.id }}"}
                        })
                        act_list.append(_rule_context_stamp(rname, eid, ctx_inputs))
                        act_list.append({"service": f"homeassistant.{service}", "target": {"entity_id": eid}})
                elif act["type"] == "rule_ctrl":
                    target_rule = act["rule"]
                    gate_target = _gate_entity(target_rule)
                    if act["op"] == "disable":
                        dur = act.get("for")
                        steps = [{"service": "input_boolean.turn_off", "target": {"entity_id": gate_target}}]
                        if dur:
                            steps.append({"delay": _dur_to_hms(dur)})
                            steps.append({"service": "input_boolean.turn_on", "target": {"entity_id": gate_target}})
                        act_list.extend(steps)
                    elif act["op"] == "enable":
                        act_list.append({"service": "input_boolean.turn_on", "target": {"entity_id": gate_target}})
                    else:
                        act_list.append({"service": "logbook.log", "data": {"name": "HASSL", "message": f"{act['op']} rule {target_rule}"}})
                elif act["type"] == "tag":
                    # Store tag value in an input_text so other automations/templates can read it
                    key = f"hassl_tag_{_slug(act['name'])}"
                    full = f"input_text.{key}"
                    ctx_inputs.setdefault(key, act["name"])
                    val = act["value"]
                    act_list.append({
                        "service": "input_text.set_value",
                        "data": {"entity_id": full, "value": str(val)}
                    })
                else:
                    # Unknown action type: log and skip (keeps generator robust)
                    act_list.append({
                        "service": "logbook.log",
                        "data": {"name": "HASSL", "message": f"Unhandled action type: {act.get('type')}"}
                    })

            conds = [gate_cond] + sched_conds
            if arm_when:
                conds.append({"condition": "state", "entity_id": armed_eid, "state": "on"})
            if cond_ha:
                conds.append(cond_ha)
            if qual_cond:
                conds.append(qual_cond)

            auto = {
                "id": cname,
                "alias": f"HASSL {rname} #{idx+1}",
                "mode": "restart",
                "trigger": triggers,
                "condition": conds,
                "action": act_list
            }
            bundled.append(auto)

    out_path = Path(outdir) / f"rules_bundled_{pkg}.yaml"
    with open(out_path, "w") as f:
        # packages expect a mapping, not a bare list
        yaml.safe_dump({"automation": bundled}, f, sort_keys=False)

    helpers_path = Path(outdir) / f"helpers_{pkg}.yaml"

    # --- Build gate names from rules & rule_ctrl targets (preserve original names for display)
    gate_names = {rule["name"] for rule in rules}
    for rule in rules:
        for clause in rule.get("clauses", []):
            for act in clause.get("actions", []):
                if act.get("type") == "rule_ctrl" and "rule" in act:
                    gate_names.add(act["rule"])

    # Load existing helpers if present
    if helpers_path.exists():
        try:
            existing = yaml.safe_load(helpers_path.read_text()) or {}
        except Exception:
            existing = {}
    else:
        existing = {}

    merged = {
        "input_text": existing.get("input_text", {}) or {},
        "input_boolean": existing.get("input_boolean", {}) or {},
        "input_number": existing.get("input_number", {}) or {},
    }

    # 3) Merge our gate booleans using the original rule name for display
    for name in sorted(n for n in gate_names if isinstance(n, str) and n.strip()):
        key = f"hassl_gate_{_slug(name)}"
        merged["input_boolean"][key] = {
            "name": f"HASSL Gate {name}",
            "initial": "on",
        }

    for rule in rules:
        if rule.get("arm_when"):
            key = f"hassl_armed_{_slug(rule['name'])}"
            merged["input_boolean"][key] = {
                "name": f"HASSL Armed {rule['name']}",
            }

    # 4) Ensure input_text helpers referenced by NOT_BY guards *and* context stamps exist
    #    (ctx_inputs maps key -> human-friendly label for display)
    for it_key, label in sorted(ctx_inputs.items()):
        merged["input_text"].setdefault(it_key, {
            "name": f"HASSL Ctx {label}",
            "max": 64
        })

    # 5) (removed) schedule helpers are emitted in package.py as template binary_sensors

    # 6) Write back
    header = "# Generated by HASSL codegen\n"
    helpers_yaml = yaml.safe_dump(merged, sort_keys=False)
    helpers_path.write_text(header + helpers_yaml)

    return str(out_path)
