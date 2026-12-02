from pathlib import Path

import pytest

from hassl import cli
from hassl.cli import parse_hassl
from hassl.semantics import analyzer as sem_analyzer
from hassl.semantics.analyzer import analyze


def _analyze(source: str):
    sem_analyzer.GLOBAL_EXPORTS = {}
    return analyze(parse_hassl(source))


def test_missing_template_fails_instead_of_disappearing():
    with pytest.raises(ValueError, match="template 'missing_template' not found"):
        _analyze(
            """
            package home.room
            use template missing_template(name="room_light")
            """
        )


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            """
            rule broken:
              if (binary_sensor.motion) then missing_light = on
            """,
            "rule 'broken' action: alias 'missing_light' not found",
        ),
        (
            """
            alias light = light.room
            rule broken:
              if (missing_motion) then light = on
            """,
            "rule 'broken' condition: alias 'missing_motion' not found",
        ),
        (
            """
            sync onoff [light.room, missing_light] as broken_sync
            """,
            "sync 'broken_sync' member: alias 'missing_light' not found",
        ),
    ],
)
def test_missing_alias_fails_with_usage_context(source, message):
    with pytest.raises(ValueError, match=message):
        _analyze(source)


def test_template_arguments_are_validated():
    source = """
    template rule motion_light(name, motion, light):
      if (motion) then light = on

    use template motion_light(
      name="room_motion",
      motion=binary_sensor.room_motion,
      typo=light.room
    )
    """
    with pytest.raises(ValueError, match="unknown argument 'typo'"):
        _analyze(source)


def test_event_value_is_not_mistaken_for_an_alias():
    _analyze(
        """
        alias button = event.wall_button
        alias light = light.room
        rule press:
          if (button == vendor_tap) then light = on
        """
    )


def test_cli_reports_source_file_for_semantic_failure(
    tmp_path: Path, monkeypatch
):
    source = tmp_path / "broken.hassl"
    source.write_text(
        """
        package home.broken
        rule broken:
          if (binary_sensor.motion) then missing_light = on
        """
    )
    monkeypatch.setattr(
        "sys.argv", ["hasslc", str(source), "-o", str(tmp_path / "out")]
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    message = str(exc_info.value)
    assert str(source) in message
    assert "package: home.broken" in message
    assert "alias 'missing_light' not found" in message
