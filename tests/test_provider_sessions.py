"""Provider account material is optional and passed outside persisted jobs."""

import pytest

from blender_terrain.providers.portugal import account
from blender_terrain.providers.registry import (
    close_provider_sessions,
    initialize_worker_sessions,
    worker_session_data,
)


def test_worker_account_is_scoped_to_its_provider_and_can_be_cleared():
    try:
        initialize_worker_sessions({
            'dgt_cdd': {'email':'test@example.invalid', 'password':'fixture'},
        })
        assert worker_session_data(('swisstopo',)) == {}
        assert worker_session_data(('dgt_cdd',)) == {
            'dgt_cdd': {'email':'test@example.invalid', 'password':'fixture'},
        }
        close_provider_sessions()
        assert account.current_session() is None
        assert worker_session_data(('dgt_cdd',)) == {}
    finally:
        close_provider_sessions()


@pytest.mark.parametrize('payload', [[], {'unknown': {}}, {'dgt_cdd': {'password':'fixture'}},
                                     {'dgt_cdd': {'email':[], 'password':'fixture'}}])
def test_invalid_worker_account_input_is_rejected_without_values_in_errors(payload):
    with pytest.raises(ValueError) as caught:
        initialize_worker_sessions(payload)
    assert 'fixture' not in str(caught.value)
