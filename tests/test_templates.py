import yaml
from tests.util_compile import run_compile

def test_template_rule_instantiates_and_gates(tmp_path):
    src = """
    package demo.test

    schedule anytime:
      enable from 00:00 to 23:59;

    template rule motion_light(name, motion, lux, light, sched=anytime):
      schedule use sched
      if (motion && lux < 50) then light = on

    use template motion_light(
      name="kitchen_motion",
      motion=motion.kitchen,
      lux=sensor.kitchen_lux,
      light=light.kitchen_main
    )
    """
    outdir = tmp_path / "out"
    ir = run_compile(src, outdir)

    pkg_slug = "demo_test"
    # rules file naming is based on outdir slug, not package id
    from hassl.codegen.rules_min import _pkg_slug as _out_slug
    rule_file = outdir / f"rules_bundled_{_out_slug(str(outdir))}.yaml"
    assert rule_file.exists(), "Expected rules_bundled YAML to be generated"

    yaml_doc = yaml.safe_load(rule_file.read_text())
    rules = yaml_doc.get("automation", [])

    rule = next((r for r in rules if r.get("alias") == "HASSL kitchen_motion #1"), None)
    assert rule is not None, "Rule 'kitchen_motion' not found in emitted YAML"

    #  Confirm schedule gate is present (either direct or inside OR condition)
    def _all_conditions(conds):
        for c in conds or []:
            yield c
            if isinstance(c, dict) and c.get("condition") in ("or", "and"):
                yield from _all_conditions(c.get("conditions") or [])

    conds = list(_all_conditions(rule.get("condition", [])))
    assert any(
        c.get("entity_id") == "binary_sensor.hassl_schedule_demo_test_anytime_active"
        for c in conds
    ), "Expected condition on 'anytime' schedule gate"

    #  Confirm basic action is present
    actions = rule.get("action", [])
    assert any(
        a.get("service") == "homeassistant.turn_on"
        and a.get("target", {}).get("entity_id") == "light.kitchen_main"
        for a in actions
    ), "Expected action to turn on 'light.kitchen_main'"


def test_light_on_merges_brightness_and_kelvin_into_one_service_call(tmp_path):
    src = """
    alias light = light.bedroom
    alias motion = binary_sensor.bedroom_motion

    rule motion_light:
      if (motion) then
        light = on;
        light.brightness = 255;
        light.kelvin = 2700
    """
    outdir = tmp_path / "out"
    run_compile(src, outdir)

    rule_file = outdir / "rules_bundled_out.yaml"
    automation = yaml.safe_load(rule_file.read_text())["automation"][0]
    light_calls = [
        action for action in automation["action"]
        if action.get("service") in ("homeassistant.turn_on", "light.turn_on")
    ]

    assert light_calls == [{
        "service": "light.turn_on",
        "target": {"entity_id": "light.bedroom"},
        "data": {"brightness": 255, "color_temp_kelvin": 2700},
    }]


def test_adjacent_light_attributes_merge_without_explicit_on(tmp_path):
    src = """
    alias stands = light.bedroom_stands
    alias motion = binary_sensor.bedroom_motion

    rule motion_light:
      if (motion) then
        stands.brightness = 255;
        stands.kelvin = 2700
    """
    outdir = tmp_path / "out"
    run_compile(src, outdir)

    automation = yaml.safe_load(
        (outdir / "rules_bundled_out.yaml").read_text()
    )["automation"][0]
    light_calls = [
        action for action in automation["action"]
        if action.get("service") == "light.turn_on"
    ]
    assert light_calls == [{
        "service": "light.turn_on",
        "target": {"entity_id": "light.bedroom_stands"},
        "data": {"brightness": 255, "color_temp_kelvin": 2700},
    }]


def test_wait_handles_condition_already_true_and_requires_full_duration(tmp_path):
    src = """
    alias light = light.bedroom
    alias motion = binary_sensor.bedroom_motion

    rule timeout:
      if (light == on) then wait (!motion for 10m) light = off
    """
    outdir = tmp_path / "out"
    run_compile(src, outdir)

    automation = yaml.safe_load(
        (outdir / "rules_bundled_out.yaml").read_text()
    )["automation"][0]
    repeat = automation["action"][0]["repeat"]
    assert repeat["sequence"][0]["wait_template"] == (
        "{{ (not (is_state('binary_sensor.bedroom_motion','on'))) }}"
    )
    assert repeat["sequence"][1]["timeout"] == "00:10:00"
    assert repeat["sequence"][1]["continue_on_timeout"] is True
    assert repeat["until"] == [{
        "condition": "template",
        "value_template": "{{ not wait.completed }}",
    }]
