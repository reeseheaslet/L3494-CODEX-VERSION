import sqlite3
from werkzeug.security import generate_password_hash
import app as site


def test_session_revocation_discussion_and_private_files(tmp_path, monkeypatch):
    path = tmp_path / 'test.db'
    password = generate_password_hash('test-password')
    db = sqlite3.connect(path)
    db.executescript('''
      CREATE TABLE members(id INTEGER PRIMARY KEY, name TEXT, email TEXT, password TEXT, role TEXT, status TEXT, linked_member_id INTEGER, profile_photo TEXT);
      CREATE TABLE discussion_categories(id INTEGER PRIMARY KEY, section TEXT);
      CREATE TABLE discussion_posts(id INTEGER PRIMARY KEY, category_id INTEGER, hidden INTEGER, archived INTEGER, locked INTEGER);
      CREATE TABLE discussion_comments(id INTEGER PRIMARY KEY, post_id INTEGER, hidden INTEGER, image_filename TEXT);
      INSERT INTO discussion_categories VALUES(1,'family'),(2,'member');
      INSERT INTO discussion_posts VALUES(1,1,0,0,1),(2,2,0,0,0);
    ''')
    db.execute("INSERT INTO members VALUES (1,'Family','f@example.test',?,'family','active',NULL,NULL)", (password,))
    db.commit(); db.close()
    def connect():
        c = sqlite3.connect(path); c.row_factory = sqlite3.Row; return c
    monkeypatch.setattr(site, 'get_db', connect)
    monkeypatch.setitem(site.app.config, 'WTF_CSRF_ENABLED', False)
    client = site.app.test_client()
    assert client.get('/static/documents/secret.pdf').status_code == 401
    with client.session_transaction() as session:
        session.update(user_id=1, role='family', password_version=site.session_password_version(password))
    assert client.get('/static/documents/secret.pdf').status_code == 403
    assert client.get('/family/discussions/post/2').status_code == 404
    assert client.post('/family/discussions/post/1/comment', data={'body':'no'}).status_code == 403
    assert client.get('/family/discussions/post/2/comments').status_code == 404
    db = connect(); db.execute("UPDATE members SET status='suspended' WHERE id=1"); db.commit(); db.close()
    assert client.get('/static/documents/secret.pdf').status_code == 401
    with client.session_transaction() as session:
        assert 'user_id' not in session
