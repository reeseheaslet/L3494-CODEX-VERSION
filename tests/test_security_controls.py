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


def security_db(tmp_path, monkeypatch):
    import db as schema
    path = tmp_path / 'full.db'
    monkeypatch.setattr(schema, 'DB_PATH', str(path))
    schema.init_db()
    def connect():
        c = sqlite3.connect(path); c.row_factory = sqlite3.Row; return c
    monkeypatch.setattr(site, 'get_db', connect)
    monkeypatch.setattr(site.app, 'instance_path', str(tmp_path / 'instance'))
    monkeypatch.setitem(site.app.config, 'WTF_CSRF_ENABLED', False)
    monkeypatch.setitem(site.app.config, 'TESTING', True)
    monkeypatch.setattr(site, 'send_push_notification', lambda *a, **kw: None)
    monkeypatch.setattr(site, 'send_push_to_user', lambda *a, **kw: None)
    monkeypatch.setattr(site, 'notify_mentions', lambda *a, **kw: None)
    site.run_migrations()
    pw = generate_password_hash('original-pass')
    with connect() as db:
        db.execute("INSERT INTO members(id,name,email,password,role,status) VALUES (100,'Admin','a@test.invalid',?,'admin','active')", (pw,))
        db.execute("INSERT INTO members(id,name,email,password,role,status) VALUES (101,'Family','f@test.invalid',?,'family','active')", (pw,))
        db.execute("INSERT INTO members(id,name,email,password,role,status) VALUES (102,'Member','m@test.invalid',?,'member','active')", (pw,))
        db.execute("INSERT INTO discussion_categories(id,name,slug,section) VALUES(100,'Family','test-family','family'),(101,'Member','test-member','member')")
        db.execute("INSERT INTO discussion_posts(id,category_id,author_id,title,body,locked,hidden) VALUES (100,100,101,'family title','family body',0,0),(101,101,102,'member title','member secret',0,0),(102,100,101,'locked','locked',1,0),(103,100,101,'hidden','hidden',0,1)")
        db.execute("INSERT INTO discussion_comments(id,post_id,author_id,body,hidden) VALUES(100,101,102,'member comment',0),(101,103,101,'hidden comment',0)")
    return connect, pw


def set_user(client, user_id, role, password):
    with client.session_transaction() as sess:
        sess.clear()
        sess.update(user_id=user_id, username='Test', role=role, member_role=role,
                    status='active', user_type='family' if role == 'family' else 'member',
                    password_version=site.session_password_version(password))


def test_suspended_deleted_and_database_error_fail_closed(tmp_path, monkeypatch):
    connect, password = security_db(tmp_path, monkeypatch)
    client = site.app.test_client()
    for condition in ('suspended', 'deleted', 'db_error'):
        set_user(client, 100, 'admin', password)
        if condition == 'suspended':
            with connect() as db: db.execute("UPDATE members SET status='suspended' WHERE id=100")
        elif condition == 'deleted':
            with connect() as db: db.execute('DELETE FROM members WHERE id=100')
        else:
            monkeypatch.setattr(site, 'get_db', lambda: (_ for _ in ()).throw(sqlite3.OperationalError('unavailable')))
        response = client.get('/admin')
        assert response.status_code == (503 if condition == 'db_error' else 302)
        with client.session_transaction() as sess: assert 'user_id' not in sess
        if condition == 'suspended':
            with connect() as db: db.execute("UPDATE members SET status='active' WHERE id=100")


def test_reset_revokes_every_token_and_existing_cookie(tmp_path, monkeypatch):
    connect, password = security_db(tmp_path, monkeypatch)
    with connect() as db:
        db.execute("INSERT INTO password_reset_tokens(member_id,token,expires_at) VALUES(102,'first','2099-01-01'),(102,'second','2099-01-01')")
    old, reset = site.app.test_client(), site.app.test_client()
    set_user(old, 102, 'member', password)
    assert reset.post('/reset-password/first', data={'password':'new-password','password_confirm':'new-password'}).status_code == 302
    with connect() as db:
        assert [r[0] for r in db.execute('SELECT used FROM password_reset_tokens WHERE member_id=102')] == [1, 1]
    assert reset.post('/reset-password/second', data={'password':'other-password','password_confirm':'other-password'}).status_code == 302
    assert old.get('/members/fireground-studio/').status_code == 302
    with old.session_transaction() as sess: assert 'user_id' not in sess


def test_discussion_sections_hidden_locked_and_polling(tmp_path, monkeypatch):
    connect, password = security_db(tmp_path, monkeypatch)
    client = site.app.test_client()
    set_user(client, 101, 'family', password)
    for path in ('/family/discussions/post/101', '/family/discussions/post/101/comments', '/family/discussions/post/103', '/family/discussions/post/103/comments'):
        assert client.get(path).status_code == 404
    assert b'member title' not in client.get('/family/discussions').data
    assert client.post('/family/discussions/post/new', data={'category_id':'101','title':'x','body':'x'}).status_code == 404
    assert client.post('/family/discussions/post/101/comment', data={'body':'x'}).status_code == 404
    assert client.post('/family/discussions/post/102/comment', data={'body':'x'}).status_code == 403
    assert client.post('/family/discussions/react', json={'comment_id':100,'reaction_type':'like'}).status_code == 404
    set_user(client, 102, 'member', password)
    assert client.get('/members/discussions/post/100').status_code == 404
    assert client.get('/members/discussions/post/100/comments').status_code == 404
    assert client.post('/members/discussions/post/100/comment', data={'body':'x'}).status_code == 404
    assert client.post('/members/discussions/new', data={'category_id':'100','title':'x','body':'x'}).status_code == 404
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM discussion_comments WHERE body='x'").fetchone()[0] == 0


def test_shared_throttle_and_security_headers(tmp_path, monkeypatch):
    monkeypatch.setattr(site.app, 'instance_path', str(tmp_path))
    for _ in range(2): assert site.auth_attempt_allowed('test', 'account', 2)
    assert not site.auth_attempt_allowed('test', 'account', 2)
    assert site.auth_attempt_allowed('test', 'other-account', 2)
    client = site.app.test_client()
    result = client.get('/login')
    assert result.headers['Strict-Transport-Security'] == 'max-age=31536000'
    assert "object-src 'none'" in result.headers['Content-Security-Policy']
    assert site.app.config['SESSION_COOKIE_SECURE'] and site.app.config['SESSION_COOKIE_SAMESITE'] == 'Lax'
    assert site.app.permanent_session_lifetime.total_seconds() == 30 * 24 * 60 * 60


def test_legacy_plaintext_login_upgrades_but_hash_is_not_a_password(tmp_path, monkeypatch):
    connect, _ = security_db(tmp_path, monkeypatch)
    with connect() as db:
        db.execute("UPDATE members SET password='old-plaintext' WHERE id=102")
    client = site.app.test_client()
    assert client.post('/login', data={'email':'m@test.invalid', 'password':'old-plaintext'}).status_code == 302
    with connect() as db: stored = db.execute('SELECT password FROM members WHERE id=102').fetchone()[0]
    assert stored != 'old-plaintext'
    with client.session_transaction() as sess: assert sess['user_id'] == 102
    client.get('/logout')
    result = client.post('/login', data={'email':'m@test.invalid', 'password':stored})
    assert result.status_code == 200
    with client.session_transaction() as sess: assert 'user_id' not in sess


def test_private_legacy_and_migrated_sources_and_deletion(tmp_path, monkeypatch):
    connect, password = security_db(tmp_path, monkeypatch)
    private = tmp_path / 'private'
    legacy = tmp_path / 'static' / 'documents'
    legacy.mkdir(parents=True)
    (legacy / 'secret.pdf').write_bytes(b'private marker')
    monkeypatch.setattr(site, 'PRIVATE_STORAGE', str(private))
    monkeypatch.setattr(site.app, 'root_path', str(tmp_path))
    client = site.app.test_client()
    assert client.get('/static/documents/secret.pdf').status_code == 401
    set_user(client, 102, 'member', password)
    response = client.get('/static/documents/secret.pdf')
    assert response.status_code == 200 and response.data == b'private marker'
    assert response.headers['Cache-Control'] == 'private, no-store'
    (private / 'documents').mkdir(parents=True)
    (private / 'documents' / 'secret.pdf').write_bytes(b'migrated marker')
    assert client.get('/static/documents/secret.pdf').data == b'migrated marker'
    site.remove_private_and_legacy('documents/secret.pdf')
    assert not (legacy / 'secret.pdf').exists()
    assert not (private / 'documents' / 'secret.pdf').exists()


def test_auth_endpoint_throttles_are_shared_and_isolated_per_identity(tmp_path, monkeypatch):
    security_db(tmp_path, monkeypatch)
    a, b = site.app.test_client(), site.app.test_client()
    for i in range(20):
        assert (a if i % 2 else b).post('/login', data={'email':'throttle@test.invalid','password':'bad'}).status_code == 200
    assert a.post('/login', data={'email':'throttle@test.invalid','password':'bad'}).status_code == 429
    assert b.post('/login', data={'email':'other@test.invalid','password':'bad'}).status_code == 200
    for i in range(5):
        assert (a if i % 2 else b).post('/forgot-password', data={'email':'unknown@test.invalid'}).status_code == 302
    assert a.post('/forgot-password', data={'email':'unknown@test.invalid'}).status_code == 429
    for i in range(10):
        assert (a if i % 2 else b).post('/reset-password/not-a-token', data={'password':'anything'}).status_code == 302
    assert a.post('/reset-password/not-a-token', data={'password':'anything'}).status_code == 429


def test_static_aliases_and_symlinks_never_bypass_private_policies(tmp_path, monkeypatch):
    connect, password = security_db(tmp_path, monkeypatch)
    static = tmp_path / 'static'
    documents = static / 'documents'
    family = static / 'images' / 'family'
    documents.mkdir(parents=True)
    family.mkdir(parents=True)
    (static / 'icons').mkdir()
    (static / 'icons' / 'public.txt').write_text('public')
    (documents / 'secret.pdf').write_bytes(b'secret doc')
    (family / 'pending.jpg').write_bytes(b'pending photo')
    with connect() as db:
        db.execute("INSERT INTO family_photos(uploader_id,filename,status) VALUES(101,'pending.jpg','pending')")
    monkeypatch.setattr(site.app, 'root_path', str(tmp_path))
    monkeypatch.setattr(site.app, 'static_folder', str(static))
    monkeypatch.setattr(site, 'PRIVATE_STORAGE', str(tmp_path / 'private'))
    client = site.app.test_client()
    assert client.get('/static/icons/public.txt').data == b'public'
    assert client.get('/static/documents/secret.pdf').status_code == 401
    for alias in ('/static/icons/%2e%2e/documents/secret.pdf', '/static/icons/%2E%2E%2Fdocuments/secret.pdf'):
        assert client.get(alias).status_code == 404
    set_user(client, 102, 'member', password)
    assert client.get('/static/images/family/pending.jpg').status_code == 404
    assert client.get('/static/documents/%2e%2e/images/family/pending.jpg').status_code == 404
    assert client.get('/static/documents/secret.pdf').data == b'secret doc'
    (static / 'icons' / 'secret.pdf').symlink_to(documents / 'secret.pdf')
    assert client.get('/static/icons/secret.pdf').status_code == 404
    (family / 'linked.jpg').symlink_to(documents / 'secret.pdf')
    assert client.get('/static/images/family/linked.jpg').status_code == 404
