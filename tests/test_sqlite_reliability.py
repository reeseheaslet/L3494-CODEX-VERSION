import sqlite3

import pytest
from flask import Flask

import db as schema
from app import handle_sqlite_operational_error


@pytest.fixture
def app_db(tmp_path, monkeypatch):
    path = tmp_path / 'isolated.db'
    monkeypatch.setattr(schema, 'DB_PATH', str(path))
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE entries (value TEXT)')
    app = Flask(__name__)
    app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=True)
    app.teardown_request(schema.close_request_connections)
    app.register_error_handler(sqlite3.OperationalError, handle_sqlite_operational_error)

    @app.route('/fail')
    def fail():
        conn = schema.get_db()
        conn.execute("INSERT INTO entries VALUES ('uncommitted')")
        raise RuntimeError('synthetic failure')

    @app.route('/write')
    def write():
        conn = schema.get_db()
        conn.execute("INSERT INTO entries VALUES ('committed')")
        conn.commit()
        return 'ok'

    @app.route('/bad-sql')
    def bad_sql():
        schema.get_db().execute('SELECT * FROM no_such_table')
        return 'unexpected'

    return app, path


def test_failed_write_rolls_back_and_releases_lock(app_db):
    app, path = app_db
    client = app.test_client()
    with pytest.raises(RuntimeError, match='synthetic failure'):
        client.get('/fail')
    assert client.get('/write').status_code == 200
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT value FROM entries').fetchall() == [('committed',)]


def test_busy_returns_retryable_503_and_recovers(app_db, monkeypatch):
    app, path = app_db
    # Simulate contention quickly without waiting for the production ten-second timeout.
    original_connect = sqlite3.connect
    monkeypatch.setattr(schema.sqlite3, 'connect', lambda *a, **kw: original_connect(*a, **{**kw, 'timeout': 0.01}))
    holder = original_connect(path)
    try:
        holder.execute('BEGIN EXCLUSIVE')
        result = app.test_client().get('/write')
        assert result.status_code == 503
        assert result.headers['Retry-After'] == '10'
    finally:
        holder.rollback()
        holder.close()
    assert app.test_client().get('/write').status_code == 200
    with original_connect(path) as conn:
        assert conn.execute('SELECT value FROM entries').fetchall() == [('committed',)]


def test_other_operational_errors_are_not_reclassified(app_db):
    app, _ = app_db
    with pytest.raises(sqlite3.OperationalError, match='no such table'):
        app.test_client().get('/bad-sql')
