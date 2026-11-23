from teky.apply.sheet import equal_option


def test_equal_option_takes_no_near_name() -> None:
    assert equal_option(["Smith and Jones College"], ["Smith & Jones College"]) == (
        "Smith and Jones College"
    )
    assert equal_option(["Smith & Jones College"], ["Smith and Jones College"]) == (
        "Smith & Jones College"
    )
    options = ["Northfield State College", "Northfield University", "Northfield State Univ"]
    assert equal_option(options, ["Northfield State University"]) is None
    # The first name that has a row wins, not the first row.
    assert equal_option(
        ["Lakemont Tech", "Lakemont State"], ["Lakemont State", "Lakemont Tech"]
    ) == ("Lakemont State")
