from lark import Transformer, v_args, Token, Tree
from ..ast import nodes

def _atom(val):
    if isinstance(val, Token):
        t = val.type
        s = str(val)
        if t in ("INT",):
            return int(s)
        if t in ("SIGNED_NUMBER", "NUMBER"):
            try:
                return int(s)
            except ValueError:
                return float(s)
        if t in ("CNAME", "STATE", "UNIT", "ONOFF", "DIMMER", "ATTRIBUTE", "SHARED", "ALL"):
            return s
        if t == "STRING":
            return s[1:-1]
    return val

def _flatten_entity_tree(val):
    if isinstance(val, Tree) and getattr(val, "data", None) == "entity":
        return ".".join(str(c) for c in val.children)
    return val

def _to_str(x):
    return str(x) if not isinstance(x, Token) else str(x)

@v_args(inline=True)
class HasslTransformer(Transformer):
    def __init__(self):
        super().__init__()
        self.stmts = []
        self.package = None
        self.imports = []
        # sticky token for day words if the parser inlines them oddly
        self._last_day_token = None

    # If your .lark declares these tokens (recommended), these hooks will fire:
    def WEEKDAYS(self, t): self._last_day_token = "weekdays"; return "weekdays"
    def WEEKENDS(self, t): self._last_day_token = "weekends"; return "weekends"
    def DAILY(self, t):    self._last_day_token = "daily";    return "daily"

    # ============ Program root ============
    def start(self, *stmts):
        try:
            return nodes.Program(statements=self.stmts, package=self.package, imports=self.imports)
        except TypeError:
            return nodes.Program(statements=self.stmts)

    # ============ Package / Import ============
    def package_decl(self, *children):
        if not children: raise ValueError("package_decl: missing children")
        dotted = children[-1]
        self.package = str(dotted)
        self.stmts.append({"type": "package", "name": self.package})
        return self.package

    def module_ref(self, *parts):
        return ".".join(str(p) for p in parts)

    def import_stmt(self, *children):
        if not children: return None
        if isinstance(children[0], Token) and str(children[0]) == "import":
            children = children[1:]
        if len(children) == 1:
            module, tail = children[0], None
        elif len(children) == 2:
            module, tail = children
        else:
            raise ValueError(f"import_stmt: unexpected children {children!r}")

        if isinstance(module, Tree) and module.data == "module_ref":
            module = ".".join(str(t.value) for t in module.children)
        else:
            module = str(module)

        kind, items, as_name = ("none", [], None)
        if tail is not None:
            if isinstance(tail, tuple) and len(tail) == 3:
                kind, items, as_name = tail
            else:
                norm = self.import_tail(tail)
                if isinstance(norm, tuple) and len(norm) == 3:
                    kind, items, as_name = norm

        imp = {"type": "import", "module": module, "kind": kind, "items": items, "as": as_name}
        self.imports.append(imp)
        self.stmts.append({"type": "import", **imp})
        return imp

    def import_tail(self, *args):
        if len(args) == 1 and isinstance(args[0], Token) and str(args[0]) == ".*":
            return ("glob", [], None)
        # Some parses drop the literal "as" token; treat a single CNAME as alias target.
        if len(args) == 1 and isinstance(args[0], (Token, str)):
            val = str(args[0])
            if val and val != ".*":
                return ("alias", [], val)
        if len(args) == 2:
            a0, a1 = args
            if isinstance(a0, Token) and str(a0) == ":":
                return ("list", a1 if isinstance(a1, list) else [a1], None)
            if (isinstance(a0, Token) and str(a0) == "as") or (isinstance(a0, str) and a0 == "as"):
                return ("alias", [], str(a1))
        if len(args) == 3 and isinstance(args[0], str):
            return args
        return ("none", [], None)

    def import_list(self, *items): return list(items)

    def import_item(self, *parts):
        if len(parts) == 1:
            return {"name": str(parts[0]), "as": None}
        return {"name": str(parts[0]), "as": str(parts[-1])}

    # ============ Templates (NEW) ============
    # These are no-ops unless your grammar includes template_* rules.
    # They simply build nodes and push them into self.stmts so the analyzer can expand them.

    # template_decl: PRIVATE? TEMPLATE template_kind CNAME "(" template_params? ")" ":" template_body
    def template_decl(self, *parts):
        private = any(isinstance(p, Token) and p.type == "PRIVATE" for p in parts)
        kind = next((str(p) for p in parts if isinstance(p, str) and p in ("rule","sync","schedule")), "rule")
        name = None
        params = []
        body = None
        seen_paren = False
        for p in parts:
            if isinstance(p, Token) and p.type == "CNAME" and name is None:
                name = str(p); continue
            # parameter list arrives as a python list (via template_params)
            if isinstance(p, list) and p and isinstance(p[0], dict) and "name" in p[0]:
                params = p; continue
            # the first non-token/non-list after ':' should be the body node (Rule/Sync/Schedule body)
            if not isinstance(p, (list, Token, str)) and p is not None:
                body = p
        t = nodes.TemplateDecl(kind=kind, name=str(name) if name else "", params=params, body=body, private=private)
        self.stmts.append(t)
        return t

    def template_kind(self, *toks):
        if not toks:
            return "rule"
        tok = toks[0]
        return str(tok)

    def template_params(self, *items):
        return list(items)

    # template_param: CNAME ("=" template_default)?
    def template_param(self, name, default=None):
        return {"name": str(name), "default": default}

    # template_default: NUMBER | STRING | CNAME
    def template_default(self, val):
        return _atom(val)

    # template_body variants – just forward the inner node as-is
    def template_rule_body(self, body): return body
    def template_sync_body(self, body): return body
    def template_schedule_body(self, body): return body

    # New: rule_body / schedule_body nodes for templates
    def rule_body(self, *clauses):
        # Produce a Rule node with empty name; analyzer will rename on instantiation
        return nodes.Rule(name="", clauses=list(clauses))

    def schedule_body(self, *clauses):
        # Produce a Schedule node with empty name; analyzer will rename on instantiation
        return nodes.Schedule(name="", clauses=list(clauses), windows=[])

    def sync_body(self, synctype, members, syncopts=None):
        invert = syncopts if isinstance(syncopts, list) else []
        # name is filled later if you 'use template ... as <name>'
        return nodes.Sync(kind=str(synctype), members=members, name="", invert=invert)

    # use_template_stmt: "use" "template" CNAME "(" call_args? ")" ("as" CNAME)?
    def use_template_stmt(self, *parts):
        name = None
        as_name = None
        args = []
        seen_as = False
        for p in parts:
            if isinstance(p, Token) and p.type == "CNAME":
                if name is None:
                    name = str(p)
                elif seen_as and as_name is None:
                    as_name = str(p)
                # else: ignore stray CNAMEs (shouldn't happen if grammar is strict)
                continue
            if isinstance(p, list):
                # call_args comes in as a list
                args = p
                continue
            if isinstance(p, str) and p == "as":
                seen_as = True
                continue
        u = nodes.UseTemplate(name=str(name) if name else "", args=args, as_name=as_name)
        self.stmts.append(u)
        return u

    # call_args: call_arg ("," call_arg)*
    def call_args(self, *items):
        return list(items)

    # call_arg: (CNAME "=" value) | value
    def call_arg(self, *parts):
        if len(parts) == 1:
            return parts[0]
        # name "=" value
        return {"name": str(parts[0]), "value": parts[-1]}

    # value: NUMBER | STRING | entity | CNAME
    def value(self, v):
        # Normalize to primitives/strings like other atoms; entities are already normalized by entity()
        return _atom(v)
    # ============ Aliases / Sync ============
    def alias(self, *args):
        private = False
        if len(args) == 2:
            name, entity = args
        else:
            priv_tok, name, entity = args
            private = (isinstance(priv_tok, Token) and priv_tok.type == "PRIVATE") or bool(priv_tok)
        entity = _flatten_entity_tree(entity)
        a = nodes.Alias(name=str(name), entity=str(entity), private=private)
        self.stmts.append(a)
        return a

    def sync(self, synctype, members, name, syncopts=None):
        invert = syncopts if isinstance(syncopts, list) else []
        s = nodes.Sync(kind=str(synctype), members=members, name=str(name), invert=invert)
        self.stmts.append(s)
        return s

    def synctype(self, tok): return str(tok)
    def syncopts(self, *args): return list(args)[-1] if args else []
    def entity_list(self, *entities): return [str(e) for e in entities]
    def member(self, val): return val

    def entity(self, *parts): return ".".join(str(p) for p in parts)

    # ============ Rules ============
    def rule(self, name, *clauses):
        r = nodes.Rule(name=str(name), clauses=list(clauses))
        self.stmts.append(r)
        return r

    def if_clause(self, *parts):
        actions = parts[-1]
        core = list(parts[:-1])
        expr = core[0]
        quals = [q for q in core[1:] if isinstance(q, dict) and "not_by" in q]
        cond = {"expr": expr}
        if quals: cond.update(quals[-1])
        return nodes.IfClause(condition=cond, actions=actions)

    def at_clause(self, time_spec, actions):
        return {"type": "at", "time": time_spec, "actions": actions}

    def schedule_transition(self, _schedule, transition):
        return {"kind": "schedule", "event": str(transition)}

    def arm_clause(self, *parts):
        expr = parts[0]
        quals = [p for p in parts[1:] if isinstance(p, dict) and "not_by" in p]
        cond = {"expr": expr}
        if quals:
            cond.update(quals[-1])
        return {"type": "arm_when", "condition": cond}

    def condition(self, expr, qual=None):
        cond = {"expr": expr}
        if qual is not None: cond.update(qual)
        return cond

    def qualifier_this(self):
        return "this"

    def qualifier_any_hassl(self):
        return "any_hassl"

    def qualifier_rule(self, name):
        return {"rule": str(name)}

    def qualifier(self, source):
        return {"not_by": source}

    def or_(self, left, right):  return {"op": "or", "left": left, "right": right}
    def and_(self, left, right): return {"op": "and", "left": left, "right": right}
    def not_(self, term):        return {"op": "not", "value": term}

    def comparison(self, left, op=None, right=None):
        if op is None: return left
        return {"op": str(op), "left": left, "right": right}

    def event_keyword(self, val): return _atom(val)
    def event_match(self, left, event_type):
        return {"op": "event_is", "left": left, "right": event_type}

    def bare_operand(self, val): return _atom(val)
    def operand(self, val): return _atom(val)
    def OP(self, tok): return str(tok)

    def actions(self, *acts): return list(acts)
    def action(self, act): return act

    def dur(self, n, unit): return f"{int(str(n))}{str(unit)}"

    def assign(self, name, state, *for_parts):
        act = {"type": "assign", "target": str(name), "state": str(state)}
        if for_parts: act["for"] = for_parts[0]
        return act

    def attr_assign(self, *parts):
        value = _atom(parts[-1])
        cnames = [str(p) for p in parts[:-1]]
        attr = cnames[-1]
        entity = ".".join(cnames[:-1])
        return {"type": "attr_assign", "entity": entity, "attr": attr, "value": value}

    def waitact(self, cond, dur, action):
        return {"type": "wait", "condition": cond, "for": _atom(dur), "then": action}

    def dur_arg(self, val):
        return _atom(val)
    
    def rulectrl(self, *parts):
        def s(x): return str(x) if isinstance(x, Token) else x
        vals = [s(p) for p in parts]
        op = next((v.lower() for v in vals if isinstance(v, str) and v.lower() in ("disable","enable")), "disable")
        name = None; keywords = {"rule", "for", "until", "disable", "enable"}
        if "rule" in [str(v).lower() for v in vals if isinstance(v, str)]:
            for i, v in enumerate(vals):
                if isinstance(v, str) and v.lower() == "rule" and i + 1 < len(vals):
                    name = vals[i + 1]; break
        if name is None:
            for v in vals:
                if isinstance(v, str) and v.lower() not in keywords:
                    name = v; break
        if name is None:
            raise ValueError(f"rulectrl: could not determine rule name from parts={vals!r}")
        payload = {}
        try: start_idx = vals.index(name) + 1
        except ValueError: start_idx = 1
        i = start_idx
        while i < len(vals):
            v = vals[i]; vlow = str(v).lower() if isinstance(v, str) else ""
            if vlow == "for" and i + 1 < len(vals): payload["for"] = vals[i + 1]; i += 2; continue
            if vlow == "until" and i + 1 < len(vals): payload["until"] = vals[i + 1]; i += 2; continue
            i += 1
        if not payload:
            for v in vals[start_idx:]:
                if isinstance(v, str) and any(v.endswith(u) for u in ("ms","s","m","h","d")):
                    payload["for"] = v; break
        if not payload: payload["for"] = "0s"
        return {"type": "rule_ctrl", "op": op, "rule": str(name), **payload}

    def tagact(self, name, val):
        return {"type": "tag", "name": str(name), "value": _atom(val)}

    # ============ Schedules ============
    def schedule_decl(self, *parts):
        idx = 0
        private = False
        if idx < len(parts) and isinstance(parts[idx], Token) and parts[idx].type == "PRIVATE":
            private = True; idx += 1
        if idx < len(parts) and isinstance(parts[idx], Token) and parts[idx].type == "SCHEDULE":
            idx += 1
        if idx >= len(parts):
            raise ValueError("schedule_decl: missing schedule name")
        name = str(parts[idx]); idx += 1
        if idx < len(parts) and isinstance(parts[idx], Token) and str(parts[idx]) == ":":
            idx += 1
        clauses = [c for c in parts[idx:] if isinstance(c, dict) and c.get("type") == "schedule_clause"]
        windows = [w for w in parts[idx:] if isinstance(w, nodes.ScheduleWindow)]
        sched = nodes.Schedule(name=name, clauses=clauses, windows=windows, private=private)
        self.stmts.append(sched)
        return sched

    def rule_schedule_use(self, *args):
        names = None
        for a in args:
            if isinstance(a, list): names = a
        if names is None:
            names = [str(a) for a in args if isinstance(a, (str, Token))]
        norm = [n if isinstance(n, str) else str(n) for n in names]
        return {"type": "schedule_use", "names": norm}

    def rule_schedule_inline(self, *parts):
        clauses = [p for p in parts if isinstance(p, dict) and p.get("type") == "schedule_clause"]
        return {"type": "schedule_inline", "clauses": clauses}

    def schedule_clause(self, item=None, *rest):
        if isinstance(item, dict): return item
        for r in rest:
            if isinstance(r, dict): return r
        return item

    def schedule_legacy_clause(self, *args):
        op = "enable"; start = None; end = None
        for a in args:
            if isinstance(a, Token) and a.type in ("ENABLE","DISABLE"):
                op = str(a).lower()
            elif isinstance(a, dict) and a.get("kind") in ("clock","sun"):
                if start is None: start = a
                else: end = a if isinstance(a, dict) else end
            elif isinstance(a, dict) and ("to" in a or "until" in a):
                end = a.get("to") or a.get("until")
        d = {"type": "schedule_clause", "op": op, "from": start}
        if end is not None: d.update({"to": end})
        return d

    def schedule_op(self, tok): return str(tok).lower()
    def schedule_to(self, _to_kw, ts): return {"to": ts}
    def schedule_until(self, _until_kw, ts): return {"until": ts}
    def name_list(self, *names): return [n if isinstance(n, str) else str(n) for n in names]
    def name(self, val): return str(val)

    def time_clock(self, tok): return {"kind": "clock", "value": str(tok)}
    def time_sun(self, event_tok, offset_tok=None):
        event = str(event_tok).lower()
        off = str(offset_tok) if offset_tok is not None else "0s"
        return {"kind": "sun", "event": event, "offset": off}

    def time_spec(self, *children): return children[0] if children else None
    def rule_clause(self, item): return item

    # -------- New windows & periods --------
    def schedule_window_clause(self, *parts):
        # Reset sticky day for each clause
        self._last_day_token = None

        psel = None
        day = None
        start = None
        end = None
        holiday_mode = None
        holiday_ref = None
        prev_holidays = False
        prev_except = False

        for p in parts:
            if p is None:
                continue

            if isinstance(p, nodes.PeriodSelector):
                psel = p
                continue

            if isinstance(p, str) and p in ("weekdays", "weekends", "daily"):
                day = p; continue

            if isinstance(p, Tree) and getattr(p, "data", None) == "day_selector":
                if p.children:
                    val = str(p.children[0]).lower()
                    if val in ("weekdays", "weekends", "daily"): day = val
                continue

            if isinstance(p, tuple) and p and p[0] == "time":
                start, end = p[1], p[2]; continue
            if isinstance(p, dict) and "start" in p and "end" in p:
                start, end = p["start"], p["end"]; continue

            if isinstance(p, tuple) and p and p[0] == "holiday_mod":
                holiday_mode, holiday_ref = p[1], p[2]
                prev_holidays = False; prev_except = False
                continue

            if isinstance(p, Token):
                sval = str(p).lower()
                if sval == "except": prev_except = True; continue
                if sval in ("holiday", "holidays"): prev_holidays = True; continue
                if sval in ("weekdays", "weekends", "daily"): day = sval; continue
                if p.type == "CNAME" and prev_holidays and holiday_ref is None:
                    holiday_ref = str(p)
                    holiday_mode = "except" if prev_except else "only"
                    prev_holidays = False; prev_except = False
                    continue

            if isinstance(p, str):
                sval = p.lower()
                if sval == "except": prev_except = True; continue
                if sval in ("holiday", "holidays"): prev_holidays = True; continue
                if prev_holidays and holiday_ref is None and sval not in ("on","holidays",";",";"):
                    holiday_ref = p
                    holiday_mode = "except" if prev_except else "only"
                    prev_holidays = False; prev_except = False
                    continue

        if day is None and self._last_day_token:
            day = self._last_day_token
        if day is None:
            day = "daily"

        if day in ("weekdays", "weekends") and holiday_ref and not holiday_mode:
            holiday_mode = "except"

        return nodes.ScheduleWindow(
            start=start if start is not None else {"kind": "clock", "value": "00:00"},
            end=end if end is not None else {"kind": "clock", "value": "00:00"},
            day_selector=day,
            period=psel,
            holiday_ref=holiday_ref,
            holiday_mode=holiday_mode
        )

    def sched_holiday_only(self, *args):
        ident = None; start=None; end=None; psel=None
        for a in args:
            if isinstance(a, nodes.PeriodSelector): psel = a
            elif isinstance(a, Token) and a.type == "CNAME": ident = str(a)
            elif isinstance(a, tuple) and a and a[0] == "time": start, end = a[1], a[2]
            elif isinstance(a, dict) and "start" in a and "end" in a: start, end = a["start"], a["end"]
            elif isinstance(a, str) and a not in ("on","holidays",";"): ident = a
        return nodes.ScheduleWindow(
                                    start=start if start is not None else {"kind": "clock", "value": "00:00"},
                                    end=end if end is not None else {"kind": "clock", "value": "00:00"},
                                    day_selector="daily", period=psel,
                                    holiday_ref=str(ident) if ident is not None else "",
                                    holiday_mode="only")

    def period(self, *args):
        for a in args:
            if isinstance(a, nodes.PeriodSelector): return a
        return args[0] if args else None

    def month_range(self, *parts):
        items = [str(x) for x in parts if not (isinstance(x, Token) and str(x) == "..")]
        dots = any(isinstance(x, Token) and str(x) == ".." for x in parts)
        if dots:
            if len(items) < 2: raise ValueError("month_range: expected A .. B")
            return nodes.PeriodSelector(kind="months", data={"range": [items[0], items[1]]})
        return nodes.PeriodSelector(kind="months", data={"list": items})

    def mmdd_range(self, *args):
        vals = [str(a) for a in args if not (isinstance(a, Token) and str(a) == "..")]
        a = vals[0] if vals else "01-01"
        b = vals[1] if len(vals) > 1 else "01-01"
        return nodes.PeriodSelector(kind="dates", data={"start": a, "end": b})

    def ymd_range(self, *args):
        vals = [str(a) for a in args if not (isinstance(a, Token) and str(a) == "..")]
        a = vals[0] if vals else "1970-01-01"
        b = vals[1] if len(vals) > 1 else "1970-01-01"
        return nodes.PeriodSelector(kind="range", data={"start": a, "end": b})

    def day_selector(self, *args):
        if not args:
            val = self._last_day_token
            self._last_day_token = None
            return val or "daily"
        tok = str(args[0]).lower()
        if tok in ("weekday", "wd", "mon-fri", "monfri"): return "weekdays"
        if tok in ("weekend", "we", "sat-sun", "satsun"): return "weekends"
        if tok in ("weekdays", "weekends", "daily"): return tok
        return tok

    def time_range(self, *args):
        from lark import Token
        parts = [a for a in args if not (isinstance(a, Token) and str(a) == "-")]
        specs = [p for p in parts if isinstance(p, dict) and p.get("kind") in ("clock", "sun")]
        if len(specs) >= 2:
            return ("time", specs[0], specs[1])
        times = [str(p) for p in parts if isinstance(p, Token) and p.type == "TIME_HHMM"]
        if len(times) >= 2: return ("time", times[0], times[1])
        s_parts = [str(p) for p in parts if not isinstance(p, Token)]
        if len(s_parts) >= 2 and ":" in s_parts[0] and ":" in s_parts[1]:
            return ("time", s_parts[0], s_parts[1])
        if len(parts) == 1 and isinstance(parts[0], (str, Token)):
            val = str(parts[0])
            if "-" in val and ":" in val:
                a, b = val.split("-", 1)
                return ("time", a.strip(), b.strip())
        return ("time", "00:00", "00:00")

    def holiday_mod(self, *args):
        mode = "only"; ident = None
        for a in args:
            s = str(a).lower()
            if s == "except": mode = "except"
            elif s in ("on","only"): mode = "only"
            if isinstance(a, Token) and a.type == "CNAME":
                ident = str(a)
            elif isinstance(a, str) and s not in ("holiday","holidays","except","on","only",":",";"):
                ident = str(a)
        return ("holiday_mod", mode, ident or "")

    # ============ Holidays declaration ============
    def holidays_decl(self, *children):
        ident = None; kvs = []
        for ch in children:
            if ident is None:
                if isinstance(ch, Token) and ch.type == "CNAME":
                    ident = str(ch); continue
                if isinstance(ch, str):
                    ident = ch; continue
            if isinstance(ch, tuple) and len(ch) == 2 and isinstance(ch[0], str):
                kvs.append(ch)

        params = {"country": None, "province": None, "add": [], "remove": [], "workdays": None, "excludes": None}
        for k, v in kvs: params[k] = v

        def unq(s):
            if isinstance(s, str) and len(s) >= 2 and s[0] == s[-1] == '"': return s[1:-1]
            return s

        country = unq(params["country"])
        province = unq(params["province"])
        add = [unq(s) for s in (params["add"] or [])]
        remove = [unq(s) for s in (params["remove"] or [])]
        workdays = params["workdays"] or ["mon", "tue", "wed", "thu", "fri"]
        excludes = params["excludes"] or ["sat", "sun", "holiday"]

        hs = nodes.HolidaySet(id=str(ident) if ident is not None else "", country=country, province=province,
                              add=add, remove=remove, workdays=workdays, excludes=excludes)
        self.stmts.append(hs)
        return hs

    def holi_country(self, s): return ("country", str(s))
    def holi_province(self, s): return ("province", str(s))
    def holi_workdays(self, items): return ("workdays", items)
    def holi_excludes(self, items): return ("excludes", items)
    def holi_add(self, items): return ("add", items)
    def holi_remove(self, items): return ("remove", items)

    def daylist(self, *days): return [str(d) for d in days]
    def excludelist(self, *xs): return [str(x) for x in xs]
    def datestr_list(self, *xs): return [str(x) for x in xs]
    def DATESTR(self, t): return str(t)
