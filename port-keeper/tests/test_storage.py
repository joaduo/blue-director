import os
import stat

import pytest
import yaml

from port_keeper.models import ServiceRecord
from port_keeper.storage import RegistryCorruptError, Storage


def test_missing_file_loads_empty(tmp_path):
    storage = Storage(tmp_path / "registry.yaml")
    storage.load()
    assert storage.services == []


def test_write_and_reload_round_trip(tmp_path):
    path = tmp_path / "registry.yaml"
    storage = Storage(path)
    storage.load()
    rec = ServiceRecord(group="g", env="dev", role="r", port=8000, token="tok")
    storage.write([rec])

    fresh = Storage(path)
    fresh.load()
    assert fresh.services == [rec]


def test_written_file_is_mode_600(tmp_path):
    path = tmp_path / "registry.yaml"
    Storage(path).write([])
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_corrupt_yaml_raises(tmp_path):
    path = tmp_path / "registry.yaml"
    path.write_text(":\n  - [unbalanced")
    storage = Storage(path)
    with pytest.raises(RegistryCorruptError):
        storage.load()


def test_invalid_entry_raises(tmp_path):
    path = tmp_path / "registry.yaml"
    path.write_text(yaml.safe_dump({"version": 1, "services": [{"group": "g"}]}))
    with pytest.raises(RegistryCorruptError):
        Storage(path).load()


def test_slash_in_name_marks_registry_corrupt(tmp_path):
    path = tmp_path / "registry.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "services": [
                    {"group": "a/b", "env": "dev", "role": "api", "port": 8010}
                ],
            }
        )
    )
    with pytest.raises(RegistryCorruptError):
        Storage(path).load()


def test_maybe_reload_picks_up_external_edit(tmp_path):
    path = tmp_path / "registry.yaml"
    storage = Storage(path)
    storage.load()
    assert storage.services == []

    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "services": [
                    {"group": "g", "env": "dev", "role": "api", "port": 8010}
                ],
            }
        )
    )
    assert storage.maybe_reload() is True
    assert storage.services[0].port == 8010
    assert storage.maybe_reload() is False  # no further changes


def test_failed_reload_keeps_last_good_state(tmp_path):
    path = tmp_path / "registry.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "services": [
                    {"group": "g", "env": "dev", "role": "api", "port": 8010}
                ],
            }
        )
    )
    storage = Storage(path)
    storage.load()

    path.write_text("definitely: not: valid: yaml: [")
    with pytest.raises(RegistryCorruptError):
        storage.maybe_reload()
    assert storage.services[0].port == 8010
