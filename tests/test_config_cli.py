from pathlib import Path

import pytest

from lore import __version__
from lore.cli import main
from lore.config import load_config


def test_default_config_paths(monkeypatch, tmp_path):
    monkeypatch.delenv("LORE_DATA_ROOT", raising=False)
    monkeypatch.delenv("LORE_STATE_DIR", raising=False)
    monkeypatch.setattr("lore.config.Path.home", lambda: tmp_path)
    monkeypatch.setattr("lore.config.user_config_path", lambda *args, **kwargs: tmp_path / "cfg")
    monkeypatch.setattr("lore.config.user_data_path", lambda *args, **kwargs: tmp_path / "state")
    config = load_config()
    assert config.data_root == tmp_path / "lore-data"
    assert config.state_dir == tmp_path / "state"
    assert config.allowed_hosts == ()


def test_config_override_precedence_and_separation(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('data_root = "vault"\nstate_dir = "state"\n')
    monkeypatch.delenv("LORE_DATA_ROOT", raising=False)
    monkeypatch.delenv("LORE_STATE_DIR", raising=False)
    config = load_config(path)
    assert config.data_root == tmp_path / "vault"
    assert config.state_dir == tmp_path / "state"
    monkeypatch.setenv("LORE_DATA_ROOT", str(tmp_path / "env-vault"))
    monkeypatch.setenv("LORE_STATE_DIR", str(tmp_path / "env-state"))
    assert load_config(path).data_root == tmp_path / "env-vault"
    assert load_config(path).state_dir == tmp_path / "env-state"
    config = load_config(path, data_root=tmp_path / "explicit", state_dir=tmp_path / "elsewhere")
    assert config.data_root == tmp_path / "explicit"
    assert config.state_dir == tmp_path / "elsewhere"
    with pytest.raises(ValueError, match="outside the data root"):
        load_config(path, data_root=tmp_path / "vault", state_dir=tmp_path / "vault" / "state")
    with pytest.raises(ValueError, match="source code"):
        load_config(path, data_root=Path(__file__).resolve().parents[1])


def test_cli_version_and_reindex(service, monkeypatch, capsys):
    with pytest.raises(SystemExit) as caught:
        main(["--version"])
    assert caught.value.code == 0
    assert capsys.readouterr().out.strip() == f"lore {__version__}"
    service.create_note("Fictional note")
    monkeypatch.setenv("LORE_DATA_ROOT", str(service.config.data_root))
    monkeypatch.setenv("LORE_STATE_DIR", str(service.config.state_dir))
    assert main(["reindex"]) == 0
    assert capsys.readouterr().out == "Indexed 1 notes.\n"


def test_allowed_hosts_accepts_only_exact_hostnames_and_ips(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('allowed_hosts = ["lore.example", "127.0.0.1", "[::1]"]\n')
    assert load_config(path).allowed_hosts == ("lore.example", "127.0.0.1", "[::1]")
    for invalid in ('"localhost"', '["localhost:*"]', '["*.example"]', '["localhost:8765"]'):
        path.write_text(f"[server]\nallowed_hosts = {invalid}\n")
        with pytest.raises(ValueError, match="allowed_hosts"):
            load_config(path)


def test_serve_cli_overrides_config(service, monkeypatch):
    monkeypatch.setattr("lore.cli.load_config", lambda: service.config)
    calls = []
    monkeypatch.setattr("uvicorn.run", lambda app, **options: calls.append(options))
    assert main(["serve"]) == 0
    assert main(["serve", "--host", "127.0.0.2", "--port", "7878"]) == 0
    assert [(call["host"], call["port"], call["workers"]) for call in calls] == [
        ("127.0.0.1", 8765, 1),
        ("127.0.0.2", 7878, 1),
    ]
