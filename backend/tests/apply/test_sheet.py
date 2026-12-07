from teky.apply.sheet import equal_option, school_option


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


def test_equal_option_never_drops_a_tag() -> None:
    # A single row, a pill or a plain answer: no other rows to tell a campus from.
    assert equal_option(["Lakemont College - SUNY"], ["Lakemont College"]) is None
    assert equal_option(["Lakemont College (MO)"], ["Lakemont College"]) is None
    assert equal_option(["Yes - USA", "No"], ["Yes"]) is None
    assert equal_option(["High School - GED", "Some College - AA"], ["High School"]) is None


def test_school_option_takes_a_row_tagged_with_its_system_or_initials() -> None:
    # The way a list writes a state system's campuses, or a school's own initials.
    assert school_option(
        ["Lakemont College - SUNY", "SUNY Lakemont State"], ["Lakemont College"]
    ) == ("Lakemont College - SUNY")
    assert school_option(["CUNY - Northfield College"], ["Northfield College"]) == (
        "CUNY - Northfield College"
    )
    assert school_option(
        ["National University of Lakemont (NUL)"], ["National University of Lakemont"]
    ) == ("National University of Lakemont (NUL)")
    # The row that is the name itself still comes first.
    assert school_option(["Lakemont College - SUNY", "Lakemont College"], ["Lakemont College"]) == (
        "Lakemont College"
    )


def test_school_option_never_takes_another_campus_or_school() -> None:
    def refused(rows: list[str], name: str) -> None:
        assert school_option(rows, [name]) is None, rows

    refused(["Lakemont University - Fort Wayne"], "Lakemont University")
    refused(["Lakemont University - LUFW", "Lakemont University - LUE"], "Lakemont University")
    refused(["Lakemont College - SUNY", "CUNY - Lakemont College"], "Lakemont College")
    # A state code, or initials that aren't the school's own: a different school or campus.
    refused(
        ["St. Lakemont's University", "Saint Lakemont's University (MN)"],
        "Saint Lakemont's University",
    )
    refused(["Northfield College Chicago", "Northfield College (MO)"], "Northfield College")
    refused(["Northfield College (MO)"], "Northfield College")
    refused(["Northfield College (NC)"], "Northfield College")
    refused(["Lakemont University Westbrook", "Lakemont University - LUPUI"], "Lakemont University")
    refused(["Lakemont University - LUPUI"], "Lakemont University")
    refused(["UNIVERSITY OF LAKEMONT - FLINT"], "University of Lakemont")
    # Other campuses written out beside the tagged row.
    refused(
        ["University of Lakemont - SUNY", "University of Lakemont Westbrook"],
        "University of Lakemont",
    )
    # Only a row's tag is dropped: a name with one is a particular campus.
    refused(["Lakemont University"], "Lakemont University - LUFW")
    # Only for a school.
    refused(["Yes - USA", "No"], "Yes")
