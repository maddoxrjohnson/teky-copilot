import pytest

from teky.apply.form import normalize_fields


@pytest.mark.parametrize(
    ("label", "required"),
    [
        ("LinkedIn Profile *preferred*", False),
        ("Additional links *optional*", False),
        ("Name *", True),
        ("Email*", True),
        ("Phone **", True),
        ("Name ✱", True),
        ("Website (required)", True),
    ],
)
def test_required_mark_ignores_an_emphasised_qualifier(label: str, required: bool) -> None:
    (field,) = normalize_fields([{"key": "k", "label": label, "kind": "text"}])
    assert field.required is required


def test_an_emphasised_qualifier_stays_readable_in_the_label() -> None:
    (field,) = normalize_fields(
        [{"key": "k", "label": "LinkedIn Profile *preferred*", "kind": "url"}]
    )
    assert field.label == "LinkedIn Profile (preferred)"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("*Preferred location*", "Preferred location"),
        ("Location *preferred office*", "Location preferred office"),
        ("Portfolio *if any*", "Portfolio (if any)"),
    ],
)
def test_only_a_known_qualifier_after_the_label_goes_in_parentheses(
    label: str, expected: str
) -> None:
    (field,) = normalize_fields([{"key": "k", "label": label, "kind": "text"}])
    assert (field.label, field.required) == (expected, False)
