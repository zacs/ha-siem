"""Plain-text alert titles and bodies."""

from custom_components.siem.core.messages import alert_message, alert_title, house_mode_message, house_mode_title, timeline_line


def test_alert_message_keeps_the_latest_lines():
    assert alert_title("verify", None) == "SIEM verify: the house"
    assert alert_title("alarm", "Kitchen") == "SIEM alarm: Kitchen"
    assert timeline_line("14:02", "Back Door", "An exterior door or window opened", 40) == "14:02 Back Door: An exterior door or window opened (+40)"
    assert timeline_line("14:05", "Alice arrived home", None, -60) == "14:05 Alice arrived home (-60)"
    lines = [f"line {i}" for i in range(8)]
    assert alert_message(41.6, "vacant", lines).splitlines() == ["Score 42, house vacant.", "line 3", "line 4", "line 5", "line 6", "line 7"]
    assert alert_message(20, "guest", [], again=True) == "Score 20, house guest, score doubled since the last alert."


def test_house_mode_message_says_from_what_to_what_and_why():
    assert house_mode_title("vacant") == "SIEM: house now vacant"
    assert house_mode_message("guest", "vacant", "nobody is home") == "Guest to vacant: nobody is home."
    assert house_mode_message("guest", "vacant", "nobody is home", "a resident came home").splitlines()[1] == (
        "Whoever was let in no longer counts as inside: a resident came home."
    )


def test_a_house_mode_change_while_down_says_so():
    assert house_mode_message("family", "vacant", "nobody is home", while_down=True).splitlines() == [
        "Family to vacant: nobody is home.",
        "It changed while Home Assistant or SIEM was restarting.",
    ]
