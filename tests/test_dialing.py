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


def test_tracked_phone_routes_signal_ringing_before_entering_ari(tmp_path):
    from app.admin import SettingsStore
    from app.telephony_config import TelephonyConfigSync
    store = SettingsStore(str(tmp_path / 'settings.db'), 'a' * 40)
    store.save_extension({'extension': '101', 'sip_password': 'secret', 'active': True})
    dialplan = TelephonyConfigSync(store, None, str(tmp_path / 'pjsip.conf')).render_dialplan()
    for line in dialplan.splitlines():
        if 'Stasis(engineerip,internal,' in line or 'Stasis(engineerip,phone_outbound,' in line:
            assert ' same => n,Ringing()\n' + line in dialplan
    assert 'Stasis(engineerip,internal,' in dialplan
    assert 'Stasis(engineerip,phone_outbound,' in dialplan
