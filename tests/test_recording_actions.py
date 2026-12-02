from types import SimpleNamespace

import pytest

from app.asterisk_client import AsteriskClient, AsteriskError
from app.models import Call
from test_provisioning import make_app, customer_client, admin_client


def setup_recording(tmp_path, *, status='failed', name='call-test', ended=True):
    app = make_app(tmp_path)
    customer, owner = customer_client(app, 'recording-owner')
    service = app.extensions['telephony_service']
    service.store.create(Call(call_id='recording-action', contact_id=None, member_id=None,
                              extension='101', phone='+13025550123', owner_user_id=owner,
                              status='failed', ended_at='2026-11-19T10:00:00+00:00' if ended else None,
                              recording_status=status, recording_name=name))
    return app, customer, service


def test_delete_failed_audio_preserves_call_and_is_idempotent(tmp_path):
    app, customer, service = setup_recording(tmp_path)
    deleted = []
    service.asterisk.delete_stored_recording = lambda name, **kw: deleted.append((name, kw)) or True
    url = '/admin/api/recordings/recording-action'
    assert app.test_client().delete(url).status_code == 401
    assert customer.client.delete(url).status_code == 403  # no CSRF
    stranger, _ = customer_client(app, 'other-recording-owner')
    assert stranger.delete(url).status_code == 404
    assert deleted == []
    assert customer.delete(url).status_code == 200
    assert deleted == [('call-test', {'missing_ok': True})]
    call = service.store.get('recording-action')
    assert call.status == 'failed'
    assert call.recording_status == 'deleted'
    assert customer.delete(url).status_code == 200
    assert len(deleted) == 1
    assert customer.client.get(url + '/file').status_code == 404


def test_delete_failed_entry_without_audio(tmp_path):
    _, customer, service = setup_recording(tmp_path, name=None)
    assert customer.delete('/admin/api/recordings/recording-action').status_code == 200
    assert service.store.get('recording-action').recording_status == 'deleted'


def test_ari_failure_does_not_hide_recording(tmp_path):
    _, customer, service = setup_recording(tmp_path)
    service.asterisk.delete_stored_recording = lambda *a, **kw: False
    assert customer.delete('/admin/api/recordings/recording-action').status_code == 502
    assert service.store.get('recording-action').recording_status == 'failed'


@pytest.mark.parametrize('status,ended', [('recording', True), ('finalizing', True), ('failed', False)])
def test_active_recordings_cannot_be_deleted(tmp_path, status, ended):
    _, customer, _ = setup_recording(tmp_path, status=status, ended=ended)
    assert customer.delete('/admin/api/recordings/recording-action').status_code == 409


def test_admin_can_delete_finalized_recording(tmp_path):
    app, _, service = setup_recording(tmp_path, status='finalized')
    service.asterisk.delete_stored_recording = lambda *a, **kw: True
    assert admin_client(app).delete('/admin/api/recordings/recording-action').status_code == 200


def test_download_uses_attachment_and_streams_audio(tmp_path):
    _, customer, service = setup_recording(tmp_path, status='finalized')
    closed = []
    service.asterisk.open_stored_recording = lambda *a: SimpleNamespace(
        headers={'Content-Type': 'audio/wav'}, status_code=200,
        iter_content=lambda size: iter([b'wave-data']), close=lambda: closed.append(True))
    url = '/admin/api/recordings/recording-action/file'
    assert customer.client.get(url).headers['Content-Disposition'].startswith('inline;')
    response = customer.client.get(url + '?download=1')
    assert response.headers['Content-Disposition'].startswith('attachment;')
    assert response.data == b'wave-data'
    assert closed


@pytest.mark.parametrize('code,expected', [(404, True), (403, False), (500, False), (None, False)])
def test_missing_audio_only_accepts_explicit_404(code, expected):
    client = object.__new__(AsteriskClient)
    def fail(*a, **kw):
        raise AsteriskError('upstream failed', status_code=code)
    client._request = fail
    assert client.delete_stored_recording('call-test', missing_ok=True) is expected
    assert client.delete_stored_recording('call-test') is False


def test_in_flight_recovery_cannot_resurrect_deleted_recording(tmp_path):
    _, customer, service = setup_recording(tmp_path)
    service.asterisk.delete_stored_recording = lambda *a, **kw: True
    def stored_before_delete(name):
        # Recovery already selected this failed call when the user deletes it.
        assert customer.delete('/admin/api/recordings/recording-action').status_code == 200
        return {'format': 'wav', 'filename': '/recording/call-test.wav'}
    service.asterisk.get_stored_recording = stored_before_delete
    events = []
    service.notify_crm = lambda *args: events.append(args)
    service.reconcile_recordings()
    assert service.store.get('recording-action').recording_status == 'deleted'
    assert events == []
