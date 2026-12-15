import pytest

from app.dialing import normalize_dial_number


@pytest.mark.parametrize('value', ['+1 (800) 444-4444', '(800) 444-4444', '8004444444', '800-444-4444', '18004444444'])
def test_nanp_formats(value):
    assert normalize_dial_number(value, '+13025559001') == '+18004444444'


@pytest.mark.parametrize('value', ['101', '*97', '+442079460123', '+919876543210', '123@evil', '911'])
def test_extensions_and_explicit_international_numbers_unchanged(value):
    assert normalize_dial_number(value, '+13025559001') == value


def test_no_implicit_us_prefix_for_other_countries():
    assert normalize_dial_number('8004444444', '+919876543210') == '8004444444'
