from pathlib import Path
import json

import pytest
import yaml

from hassl import cli


def test_validate_reports_resolved_counts_without_writing_yaml(
    tmp_path: Path, monkeypatch, capsys
):
    source = tmp_path / "room.hassl"
    source.write_text(
        """
package home.room
alias first = light.first
alias second = light.second
sync shared [first, second] as room_sync
"""
    )
    monkeypatch.chdir(tmp_path)

    cli.main(["validate", str(source)])

    output = capsys.readouterr().out
    assert "Valid: 1 source file(s), 1 package(s)" in output
    assert "2 alias(es), 1 sync(s)" in output
    assert not (tmp_path / "packages").exists()


def test_validate_rejects_sync_with_no_common_capability(tmp_path: Path, capsys):
    source = tmp_path / "bad.hassl"
    source.write_text(
        """
package home.bad
sync shared [sensor.first, sensor.second] as bad_sync
"""
    )

    with pytest.raises(SystemExit) as exc:
        cli.main(["validate", str(source)])

    assert exc.value.code == 1
    assert "resolves to no synchronizable properties" in capsys.readouterr().out


def test_explain_describes_sync_members_capabilities_and_recovery(
    tmp_path: Path, capsys
):
    source = tmp_path / "den.hassl"
    source.write_text(
        """
package home.den
sync shared [light.cans, light.fan, light.foyer] as den_sync
"""
    )

    cli.main(["explain", str(source)])

    output = capsys.readouterr().out
    assert "Package home.den" in output
    assert "den_sync (shared)" in output
    assert "Members: light.cans, light.fan, light.foyer" in output
    assert "Candidate properties: brightness, color_temp_kelvin, hs_color, onoff" in output
    assert "active only while every member reports support" in output
    assert "restored proxies reconcile to available members" in output


def test_explain_json_is_machine_readable(tmp_path: Path, capsys):
    source = tmp_path / "porch.hassl"
    source.write_text(
        """
package home.porch
alias porch = light.porch
rule porch_on:
  if (porch == off) then porch = on
"""
    )

    cli.main(["explain", str(source), "--json"])

    report = json.loads(capsys.readouterr().out)
    assert report[0]["package"] == "home.porch"
    assert report[0]["ir"]["aliases"] == {"porch": "light.porch"}
    assert report[0]["ir"]["rules"][0]["name"] == "porch_on"


def test_directory_compile_writes_all_packages_at_output_top_level(
    tmp_path: Path, monkeypatch
):
    source = tmp_path / "area"
    source.mkdir()
    (source / "lights.hassl").write_text(
        """
package home.area.lights
alias porch = light.porch
"""
    )
    (source / "switches.hassl").write_text(
        """
package home.area.switches
alias decorations = switch.decorations
"""
    )
    output = tmp_path / "packages"

    monkeypatch.setattr(
        "sys.argv", ["hasslc", str(source), "-o", str(output)]
    )
    cli.main()

    assert not [path for path in output.iterdir() if path.is_dir()]
    for package in ("home_area_lights", "home_area_switches"):
        expected = {
            f"helpers_{package}.yaml",
            f"scripts_{package}.yaml",
            f"rules_bundled_{package}.yaml",
        }
        assert expected <= {path.name for path in output.iterdir()}
        for filename in expected:
            if filename.endswith(".yaml"):
                assert isinstance(yaml.safe_load((output / filename).read_text()), dict)
    assert all(path.suffix == ".yaml" for path in output.iterdir())


def test_whole_home_build_keeps_room_aliases_isolated(tmp_path: Path, monkeypatch):
    source = tmp_path / "home"
    addie = source / "addie"
    wesley = source / "wesley"
    addie.mkdir(parents=True)
    wesley.mkdir(parents=True)
    (addie / "room.hassl").write_text(
        """
package home.addie
alias motion = binary_sensor.addie_motion
alias light = light.addie_lamp
rule addie_motion:
  if (motion) then light = on
"""
    )
    (wesley / "room.hassl").write_text(
        """
package home.wesley
alias motion = binary_sensor.wesley_motion
alias light = light.wesley_lamp
rule wesley_motion:
  if (motion) then light = on
"""
    )
    output = tmp_path / "packages"

    monkeypatch.setattr(
        "sys.argv",
        ["hasslc", str(source), "-o", str(output), "--module-root", str(tmp_path)],
    )
    cli.main()

    addie_rules = (output / "rules_bundled_home_addie.yaml").read_text()
    wesley_rules = (output / "rules_bundled_home_wesley.yaml").read_text()
    assert "binary_sensor.addie_motion" in addie_rules
    assert "light.addie_lamp" in addie_rules
    assert "wesley" not in addie_rules
    assert "binary_sensor.wesley_motion" in wesley_rules
    assert "light.wesley_lamp" in wesley_rules
    assert "addie" not in wesley_rules


def test_autoloaded_common_schedule_is_referenced_but_not_embedded(
    tmp_path: Path, monkeypatch
):
    source_root = tmp_path / "src"
    common = source_root / "home" / "common" / "schedules.hassl"
    common.parent.mkdir(parents=True)
    common.write_text(
        """
package home.common.schedules
schedule night:
  enable from sunset until sunrise;
"""
    )
    porch = source_root / "home" / "porch" / "lights.hassl"
    porch.parent.mkdir(parents=True)
    porch.write_text(
        """
package home.porch.lights
import home.common.schedules.*
alias porch = light.porch
rule porch_schedule:
  schedule use night
  at schedule start then porch = on
  at schedule stop then porch = off
"""
    )
    output = tmp_path / "packages"

    monkeypatch.setattr(
        "sys.argv",
        [
            "hasslc",
            str(porch.parent),
            "-o",
            str(output),
            "--module-root",
            str(source_root),
        ],
    )
    cli.main()

    names = {path.name for path in output.iterdir()}
    assert "rules_bundled_home_porch_lights.yaml" in names
    assert not any("home_common_schedules" in name for name in names)

    rules = (output / "rules_bundled_home_porch_lights.yaml").read_text()
    assert "binary_sensor.hassl_schedule_home_common_schedules_night_active" in rules


def test_room_compile_resolves_imports_relative_to_top_level_namespace(
    tmp_path: Path, monkeypatch
):
    source_root = tmp_path / "src"
    common = source_root / "home" / "common" / "schedules.hassl"
    common.parent.mkdir(parents=True)
    common.write_text(
        """
package home.common.schedules
schedule night:
  enable from sunset until sunrise;
"""
    )

    room = source_root / "home" / "porch"
    room.mkdir(parents=True)
    (room / "aliases.hassl").write_text(
        """
package home.porch.aliases
alias light = light.porch
"""
    )
    (room / "automations.hassl").write_text(
        """
package home.porch.automations
import porch.aliases.*
import common.schedules.*

rule porch_night:
  schedule use night
  if (light == off) then light = on
"""
    )
    output = tmp_path / "packages" / "porch"

    monkeypatch.setattr(
        "sys.argv",
        [
            "hasslc",
            str(room),
            "-o",
            str(output),
            "--module-root",
            str(source_root),
        ],
    )
    cli.main()

    rules = (output / "rules_bundled_home_porch_automations.yaml").read_text()
    assert "alias: 'HASSL porch_night #1'" in rules
    assert "binary_sensor.hassl_schedule_home_common_schedules_night_active" in rules
    assert not any("home_common_schedules" in path.name for path in output.iterdir())
