import sqlite3

import pytest

import app as union_app
import db as schema


@pytest.fixture
def deletion_client(tmp_path, monkeypatch):
    path = tmp_path / 'disposable.db'
    monkeypatch.setattr(schema, 'DB_PATH', str(path))
    schema.init_db()

    def connect():
        connection = sqlite3.connect(path)
        connection.row_factory = sqlite3.Row
        return connection

    monkeypatch.setattr(union_app, 'get_db', connect)
    monkeypatch.setitem(union_app.app.config, 'WTF_CSRF_ENABLED', False)
    monkeypatch.setitem(union_app.app.config, 'TESTING', True)
    with connect() as db:
        db.execute("INSERT INTO members (id,name,email,password,role,status) VALUES (1000,'Admin','admin@example.test','x','super_admin','active')")
        db.execute("INSERT INTO members (id, name, email, password, role, status) VALUES (1001, 'Delete me', 'delete@example.test', 'x', 'member', 'active')")
        db.execute("INSERT INTO members (id, name, email, password, role, status, linked_member_id) VALUES (1002, 'Family', 'family@example.test', 'x', 'family', 'active', 1001)")
        db.execute("INSERT INTO photo_comments (photo_id, photo_type, commenter_id, comment) VALUES (1, 'family', 1001, 'Test')")
    client = union_app.app.test_client()
    with client.session_transaction() as session:
        session['password_version'] = union_app.session_password_version('x')
        session.update(user_id=1000, role='super_admin')
    return client, connect


def test_delete_member_with_photo_comment(deletion_client):
    client, connect = deletion_client
    response = client.post('/admin/members/delete', data={'member_id': 1001})
    assert response.status_code == 302
    with connect() as db:
        assert db.execute('SELECT id FROM members WHERE id=1001').fetchone() is None
        assert db.execute('SELECT id FROM photo_comments WHERE commenter_id=1001').fetchone() is None
        assert db.execute('SELECT linked_member_id FROM members WHERE id=1002').fetchone()[0] is None


def test_failed_delete_rolls_back_all_changes(deletion_client):
    client, connect = deletion_client
    with connect() as db:
        db.execute("CREATE TRIGGER reject_member_delete BEFORE DELETE ON members WHEN OLD.id=1001 BEGIN SELECT RAISE(ABORT, 'test failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='test failure'):
        client.post('/admin/members/delete', data={'member_id': 1001})
    with connect() as db:
        assert db.execute('SELECT id FROM members WHERE id=1001').fetchone() is not None
        assert db.execute('SELECT id FROM photo_comments WHERE commenter_id=1001').fetchone() is not None
        assert db.execute('SELECT linked_member_id FROM members WHERE id=1002').fetchone()[0] == 1001
