"""Secure persistence contracts; the default suite never writes the user's vault."""

import json
import subprocess

import pytest


def test_secret_service_receives_secrets_only_through_stdin(monkeypatch):
    from blender_terrain.io.credential_store import SecretToolStore

    calls = []
    value = json.dumps({'email':'fixture@example.invalid', 'password':'fixture-secret'})

    def run(command, **kwargs):
        calls.append((command, kwargs))
        output = value.encode() if command[1] == 'lookup' else b''
        return subprocess.CompletedProcess(command, 0, output, b'')

    monkeypatch.setattr(subprocess, 'run', run)
    store = SecretToolStore('/usr/bin/secret-tool')
    store.set('BlenderTerrain.Test', value)
    assert store.get('BlenderTerrain.Test') == value
    store.delete('BlenderTerrain.Test')
    assert calls[0][1]['input'] == value.encode()
    assert all('fixture-secret' not in repr(command) for command, _ in calls)
    assert all(kwargs['shell'] is False for _, kwargs in calls)


def test_secret_service_does_not_log_backend_output(monkeypatch):
    from blender_terrain.io.credential_store import CredentialStoreError, SecretToolStore

    monkeypatch.setattr(subprocess, 'run', lambda command, **kwargs:
                        subprocess.CompletedProcess(command, 1, b'', b'fixture-secret'))
    with pytest.raises(CredentialStoreError) as caught:
        SecretToolStore('/usr/bin/secret-tool').get('BlenderTerrain.Test')
    assert 'fixture-secret' not in str(caught.value)


def test_remembered_account_can_be_restored_without_network(monkeypatch):
    from blender_terrain.providers.portugal import account
    from blender_terrain.providers.portugal.auth import CddSession

    stored = {}
    monkeypatch.setattr(account.credential_store, 'set_secret', stored.__setitem__)
    monkeypatch.setattr(account.credential_store, 'get_secret', stored.get)
    monkeypatch.setattr(
        account.credential_store, 'delete_secret', lambda key: stored.pop(key, None),
    )
    monkeypatch.setattr(CddSession, 'login', lambda self: pytest.fail('Startup must not use HTTP'))
    original = CddSession('fixture@example.invalid', 'fixture-secret')
    account.remember_account(original)
    original.close()
    restored = account.restore_account()
    assert restored is not None and not restored.connected
    assert restored.worker_credentials() == {
        'email':'fixture@example.invalid', 'password':'fixture-secret',
    }
    restored.close()
    account.forget_account()
    assert account.restore_account() is None


@pytest.mark.parametrize('value', ['not-json', '[]', '{}',
                                 '{"email":"fixture","password":[]}',
                                 '{"email":"fixture","password":""}'])
def test_invalid_saved_account_is_rejected_without_exposing_its_contents(monkeypatch, value):
    from blender_terrain.io.credential_store import CredentialStoreError
    from blender_terrain.providers.portugal import account

    monkeypatch.setattr(account.credential_store, 'get_secret', lambda key: value)
    with pytest.raises(CredentialStoreError) as caught:
        account.restore_account()
    assert value not in str(caught.value)
