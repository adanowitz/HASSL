import yaml
from pathlib import Path
from .util_compile import run_compile

def test_sync_shared_onoff(tmp_path: Path):
    src = '''
    alias a = light.kitchen
    alias b = switch.kitchen_circuit
    sync shared [a, b] as ksync
    '''
    outdir = tmp_path / "out"; ir = run_compile(src, outdir)
    helpers = (outdir / "helpers_out.yaml").read_text()
    syncfile = (outdir / "sync_out_ksync.yaml").read_text()

    data = yaml.safe_load(helpers)
    # Assert helpers contain the expected structures Home Assistant will read
    assert "input_boolean" in data
    assert "hassl_ksync_onoff" in data["input_boolean"]
    # Also sanity check input_text contexts were emitted
    assert "input_text" in data
    assert any(k.startswith("hassl_ctx_") for k in data["input_text"].keys())


def test_sync_onoff_ignores_unknown_and_unavailable_states(tmp_path: Path):
    src = '''
    alias a = light.front_left
    alias b = light.front_right
    sync onoff [a, b] as front_lights
    '''
    outdir = tmp_path / "out"
    run_compile(src, outdir)

    sync_data = yaml.safe_load((outdir / "sync_out_front_lights.yaml").read_text())
    upstream = next(
        automation
        for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync front_lights upstream onoff"
    )

    assert upstream["trigger"] == [
        {"platform": "state", "entity_id": "light.front_left", "to": "on"},
        {"platform": "state", "entity_id": "light.front_left", "to": "off"},
        {"platform": "state", "entity_id": "light.front_right", "to": "on"},
        {"platform": "state", "entity_id": "light.front_right", "to": "off"},
    ]

    choices = upstream["action"][0]["choose"]
    assert choices[0]["conditions"][0]["value_template"] == (
        "{{ trigger.to_state.state == 'on' }}"
    )
    assert choices[1]["conditions"][0]["value_template"] == (
        "{{ trigger.to_state.state == 'off' }}"
    )

    assert upstream["condition"][-1]["value_template"] == (
        "{{ trigger.from_state.state not in ['unknown', 'unavailable'] }}"
    )
    assert "trigger.to_state.context.id != hassl_ctx" in (
        upstream["condition"][0]["value_template"]
    )

    recovery = next(
        automation
        for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync front_lights recover"
    )
    assert recovery["trigger"] == [
        {"platform": "state", "entity_id": "light.front_left", "from": "unknown"},
        {"platform": "state", "entity_id": "light.front_left", "from": "unavailable"},
        {"platform": "state", "entity_id": "light.front_right", "from": "unknown"},
        {"platform": "state", "entity_id": "light.front_right", "from": "unavailable"},
    ]
    assert recovery["condition"] == [{
        "condition": "template",
        "value_template": "{{ trigger.to_state.state not in ['unknown', 'unavailable'] }}",
    }]

    left_recovery = recovery["action"][0]["choose"][0]
    assert left_recovery["conditions"][0]["value_template"] == (
        "{{ trigger.entity_id == 'light.front_left' }}"
    )
    assert recovery["mode"] == "restart"
    final_recovery = left_recovery["sequence"][-1]["choose"][0]
    assert "in ['on', 'off']" in final_recovery["conditions"][0]["value_template"]
    assert final_recovery["sequence"] == [{
        "service": "script.hassl_write_sync_front_lights_light_front_left_onoff_set",
        "data": {
            "target_state": "{{ states('input_boolean.hassl_front_lights_onoff') }}",
        },
    }]

    startup = next(
        automation
        for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync front_lights reconcile startup"
    )
    assert startup["trigger"] == [{"platform": "homeassistant", "event": "start"}]
    assert "unavailable" in (
        startup["action"][0]["choose"][0]["conditions"][0]["value_template"]
    )

    downstream = next(
        automation
        for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync front_lights downstream onoff"
    )
    assert downstream["mode"] == "restart"
    assert "max" not in downstream
    assert all(step["service"].startswith("script.") for step in downstream["action"])

    scripts = yaml.safe_load((outdir / "scripts_out.yaml").read_text())["script"]
    writer = scripts["hassl_write_sync_front_lights_light_front_left_onoff_set"]
    assert writer["mode"] == "restart"
    choices = writer["sequence"][-1]["choose"]
    assert choices[0]["sequence"][-1]["service"] == "light.turn_on"
    assert choices[1]["sequence"][-1]["service"] == "light.turn_off"


def test_sync_recovery_reapplies_attributes_before_onoff(tmp_path: Path):
    src = '''
    alias a = light.front_left
    alias b = light.front_right
    sync dimmer [a, b] as front_lights
    '''
    outdir = tmp_path / "out"
    run_compile(src, outdir)

    sync_data = yaml.safe_load((outdir / "sync_out_front_lights.yaml").read_text())
    recovery = next(
        automation
        for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync front_lights recover"
    )
    sequence = recovery["action"][0]["choose"][0]["sequence"]

    attribute_choice = sequence[0]["choose"][0]
    assert "supported_color_modes" in attribute_choice["conditions"][0]["value_template"]
    assert "hassl_front_lights_brightness" in attribute_choice["conditions"][1]["value_template"]
    assert attribute_choice["sequence"] == [{
        "service": "script.hassl_write_sync_front_lights_light_front_left_brightness_set",
        "data": {"value": "{{ states('input_number.hassl_front_lights_brightness') }}"},
    }]
    assert sequence[-1]["choose"][0]["sequence"] == [{
        "service": "script.hassl_write_sync_front_lights_light_front_left_onoff_set",
        "data": {
            "target_state": "{{ states('input_boolean.hassl_front_lights_onoff') }}",
        },
    }]

    brightness_upstream = next(
        automation
        for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync front_lights upstream brightness"
    )
    assert any(
        condition["value_template"]
        == "{{ trigger.from_state.state not in ['unknown', 'unavailable'] }}"
        for condition in brightness_upstream["condition"]
    )

    scripts = yaml.safe_load((outdir / "scripts_out.yaml").read_text())["script"]
    writer = scripts["hassl_write_sync_front_lights_light_front_left_brightness_set"]
    assert [
        step["data"]["entity_id"]
        for step in writer["sequence"]
        if step.get("service") == "input_text.set_value"
    ] == [
        "input_text.hassl_ctx_light_front_left",
        "input_text.hassl_ctx_light_front_left_brightness",
    ]


def test_sync_recovery_honors_inversion(tmp_path: Path):
    src = '''
    alias a = light.front_left
    alias b = light.front_right
    sync onoff [a, b] as front_lights { invert: b }
    '''
    outdir = tmp_path / "out"
    run_compile(src, outdir)

    sync_data = yaml.safe_load((outdir / "sync_out_front_lights.yaml").read_text())
    recovery = next(
        automation
        for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync front_lights recover"
    )
    right_recovery = recovery["action"][0]["choose"][1]
    assert right_recovery["sequence"][-1]["choose"][0]["sequence"][0]["data"]["target_state"] == (
        "{{ states('input_boolean.hassl_front_lights_onoff') }}"
    )

    scripts = yaml.safe_load((outdir / "scripts_out.yaml").read_text())["script"]
    writer = scripts["hassl_write_sync_front_lights_light_front_right_onoff_set"]
    state_choices = writer["sequence"][-1]["choose"]
    assert state_choices[0]["sequence"][-1]["service"] == "light.turn_off"
    assert state_choices[1]["sequence"][-1]["service"] == "light.turn_on"


def test_shared_light_sync_tracks_only_the_active_color_mode(tmp_path: Path):
    src = '''
    alias a = light.front_left
    alias b = light.front_right
    sync shared [a, b] as front_lights
    '''
    outdir = tmp_path / "out"
    run_compile(src, outdir)

    helpers = yaml.safe_load((outdir / "helpers_out.yaml").read_text())
    assert "hassl_front_lights_color_mode" in helpers["input_text"]
    assert "hassl_front_lights_color_temp_kelvin" in helpers["input_number"]
    assert "hassl_front_lights_color_temp" not in helpers["input_number"]

    sync_data = yaml.safe_load((outdir / "sync_out_front_lights.yaml").read_text())
    color_temp = next(
        automation for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync front_lights upstream color_temp_kelvin"
    )
    hs_color = next(
        automation for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync front_lights upstream hs_color"
    )
    assert "color_mode') == 'color_temp'" in color_temp["condition"][-1]["value_template"]
    assert "['hs', 'xy', 'rgb', 'rgbw', 'rgbww']" in hs_color["condition"][-1]["value_template"]
    assert color_temp["action"][0]["data"]["value"] == "color_temp"
    assert hs_color["action"][0]["data"]["value"] == "hs"

    scripts = yaml.safe_load((outdir / "scripts_out.yaml").read_text())["script"]
    temp_writer = scripts[
        "hassl_write_sync_front_lights_light_front_left_color_temp_kelvin_set"
    ]
    assert temp_writer["sequence"][-1]["data"] == {
        "color_temp_kelvin": "{{ value }}",
    }


def test_shared_light_recovery_skips_missing_attributes_and_blocks_cross_property_loops(
    tmp_path: Path,
):
    src = '''
    sync shared [light.living_room, light.den_fan_lights, light.foyer_lights] as den_sync
    '''
    outdir = tmp_path / "out"
    run_compile(src, outdir)

    sync_data = yaml.safe_load((outdir / "sync_out_den_sync.yaml").read_text())
    recovery = next(
        automation
        for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync den_sync recover"
    )
    living_room = recovery["action"][0]["choose"][0]

    attribute_steps = living_room["sequence"][:-1]
    assert attribute_steps
    for step in attribute_steps:
        choice = step["choose"][0]
        assert "supported_color_modes" in choice["conditions"][0]["value_template"]

    scripts = yaml.safe_load((outdir / "scripts_out.yaml").read_text())["script"]
    brightness_writer = scripts[
        "hassl_write_sync_den_sync_light_living_room_brightness_set"
    ]
    assert [
        step["data"]["entity_id"]
        for step in brightness_writer["sequence"]
        if step.get("service") == "input_text.set_value"
    ] == [
        "input_text.hassl_ctx_light_living_room",
        "input_text.hassl_ctx_light_living_room_brightness",
    ]

    upstream_onoff = next(
        automation
        for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync den_sync upstream onoff"
    )
    guard = upstream_onoff["condition"][0]["value_template"]
    assert "trigger.to_state.context.id != hassl_ctx" in guard
    assert "trigger.to_state.context.parent_id != hassl_ctx" in guard


def test_shared_light_capabilities_are_guarded_group_wide(tmp_path: Path):
    src = '''
    sync shared [light.living_room_den_cans, light.den_fan_lights, light.foyer] as den_sync
    '''
    outdir = tmp_path / "out"
    run_compile(src, outdir)

    sync_data = yaml.safe_load((outdir / "sync_out_den_sync.yaml").read_text())
    color_upstream = next(
        automation for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync den_sync upstream color_temp_kelvin"
    )
    support = next(
        condition["value_template"]
        for condition in color_upstream["condition"]
        if "supported_color_modes" in condition.get("value_template", "")
    )
    assert "light.living_room_den_cans" in support
    assert "light.den_fan_lights" in support
    assert "light.foyer" in support
    assert support.count("'color_temp' in") == 3

    color_downstream = next(
        automation for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync den_sync downstream color_temp_kelvin"
    )
    assert "light.living_room_den_cans" in color_downstream["condition"][0]["value_template"]
    color_mode_condition = next(
        condition for condition in color_downstream["condition"]
        if condition.get("entity_id") == "input_text.hassl_den_sync_color_mode"
    )
    assert color_mode_condition["state"] == "color_temp"

    scripts = yaml.safe_load((outdir / "scripts_out.yaml").read_text())["script"]
    color_writer = scripts[
        "hassl_write_sync_den_sync_light_living_room_den_cans_color_temp_kelvin_set"
    ]
    writer_guard = color_writer["sequence"][1]["value_template"]
    assert "light.living_room_den_cans" in writer_guard
    assert "light.den_fan_lights" in writer_guard
    assert "light.foyer" in writer_guard


def test_all_sync_guards_each_member_individually(tmp_path: Path):
    src = '''
    sync all [light.dimmer, light.color] as mixed_sync
    '''
    outdir = tmp_path / "out"
    run_compile(src, outdir)

    scripts = yaml.safe_load((outdir / "scripts_out.yaml").read_text())["script"]
    writer = scripts[
        "hassl_write_sync_mixed_sync_light_dimmer_color_temp_kelvin_set"
    ]
    guard = writer["sequence"][1]["value_template"]
    assert "light.dimmer" in guard
    assert "light.color" not in guard


def test_light_off_transition_cannot_republish_brightness_and_turn_group_back_on(
    tmp_path: Path,
):
    src = '''
    sync shared [light.living_room_den_cans, light.den_fan_lights, light.foyer] as den_sync
    '''
    outdir = tmp_path / "out"
    run_compile(src, outdir)

    sync_data = yaml.safe_load((outdir / "sync_out_den_sync.yaml").read_text())
    brightness_upstream = next(
        automation for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync den_sync upstream brightness"
    )
    light_state_guard = next(
        condition["value_template"]
        for condition in brightness_upstream["condition"]
        if "trigger.to_state.state == 'on'" in condition.get("value_template", "")
    )
    assert "light.foyer" in light_state_guard

    brightness_downstream = next(
        automation for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync den_sync downstream brightness"
    )
    assert {
        "condition": "state",
        "entity_id": "input_boolean.hassl_den_sync_onoff",
        "state": "on",
    } in brightness_downstream["condition"]

    onoff_downstream = next(
        automation for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync den_sync downstream onoff"
    )
    cancel_step = onoff_downstream["action"][0]["choose"][0]
    assert cancel_step["conditions"] == [{
        "condition": "state",
        "entity_id": "input_boolean.hassl_den_sync_onoff",
        "state": "off",
    }]
    cancelled = cancel_step["sequence"][0]["target"]["entity_id"]
    assert "script.hassl_write_sync_den_sync_light_foyer_brightness_set" in cancelled
    assert "script.hassl_write_sync_den_sync_light_foyer_onoff_set" not in cancelled

    scripts = yaml.safe_load((outdir / "scripts_out.yaml").read_text())["script"]
    foyer_brightness = scripts[
        "hassl_write_sync_den_sync_light_foyer_brightness_set"
    ]
    proxy_guards = [
        step for step in foyer_brightness["sequence"]
        if step.get("entity_id") == "input_boolean.hassl_den_sync_onoff"
    ]
    assert len(proxy_guards) == 2
    assert all(guard["state"] == "on" for guard in proxy_guards)

    recovery = next(
        automation for automation in sync_data["automation"]
        if automation["alias"] == "HASSL sync den_sync recover"
    )
    foyer = recovery["action"][0]["choose"][2]
    for attribute_step in foyer["sequence"][:-1]:
        conditions = attribute_step["choose"][0]["conditions"]
        assert {
            "condition": "state",
            "entity_id": "input_boolean.hassl_den_sync_onoff",
            "state": "on",
        } in conditions
