import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from offer_watcher.config import load_config, ConfigError

ROOT = Path(__file__).resolve().parents[1]

def test_examples_load():
    app, watchers = load_config(ROOT / "configs/app.yaml", ROOT / "configs/watchers")
    assert app.database_url.startswith("sqlite")
    assert len(watchers) == 1 and not watchers[0].enabled
    assert watchers[0].platforms["olx"].interval_seconds > 0

def test_missing_env_does_not_expose_values(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRET", "sensitive-value")
    app = tmp_path / "app.yaml"
    app.write_text('database_url: "${SECRET}/${MISSING_TEST_VAR}"\n')
    monkeypatch.delenv("MISSING_TEST_VAR", raising=False)
    with pytest.raises(ConfigError) as exc:
        load_config(app, tmp_path / "none")
    assert "sensitive-value" not in str(exc.value)
    assert "MISSING_TEST_VAR" in str(exc.value)

def test_expansion_is_scalar_and_validation_safe(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:secret@localhost/db")
    app = tmp_path / "app.yaml"
    app.write_text('database_url: "${DATABASE_URL}"\n')
    config, _ = load_config(app, tmp_path / "none")
    assert config.database_url.endswith('/db')
    app.write_text('database_url: "${DATABASE_URL}"\nunknown: true\n')
    with pytest.raises(ValidationError):
        load_config(app, tmp_path / "none")
    proc = subprocess.run([sys.executable, '-m', 'offer_watcher.cli', 'validate-config', '--app', str(app), '--watchers', str(tmp_path / 'none')], capture_output=True, text=True)
    assert proc.returncode != 0
    assert 'secret' not in proc.stdout + proc.stderr

def test_env_text_does_not_become_yaml_structure(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///x\nother: injected')
    p = tmp_path / 'app.yaml'
    p.write_text('database_url: "${DATABASE_URL}"\n')
    config, _ = load_config(p, tmp_path / 'missing')
    assert '\nother: injected' in config.database_url

def test_duplicate_watcher_ids(tmp_path):
    source = (ROOT / 'configs/watchers/lego-vintage.yaml').read_text()
    (tmp_path / 'one.yaml').write_text(source)
    (tmp_path / 'two.yaml').write_text(source)
    with pytest.raises(ConfigError, match='Duplicate'):
        load_config(ROOT / 'configs/app.yaml', tmp_path)
