import json
import sqlite3

import pytest
import app as union_app
import db as schema


@pytest.fixture
def setup(tmp_path, monkeypatch):
    path = tmp_path / 'test.db'
    monkeypatch.setattr(schema, 'DB_PATH', str(path))
    schema.init_db()
    def connect():
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn
    monkeypatch.setattr(union_app, 'get_db', connect)
    monkeypatch.setitem(union_app.app.config, 'TESTING', True)
    monkeypatch.setitem(union_app.app.config, 'WTF_CSRF_ENABLED', False)
    with connect() as db:
        db.execute("ALTER TABLE event_signups ADD COLUMN note TEXT DEFAULT ''")
        db.execute("INSERT INTO members (id,name,email,password,role,status) VALUES (55,'Test','test@example.test','x','member','active')")
        db.execute("INSERT INTO events (id,title,event_date,visibility,signup_enabled) VALUES (77,'Event','2099-01-01','member_portal',0)")
        db.execute("INSERT INTO event_declines (event_id,member_id) VALUES (77,55)")
        db.execute("INSERT INTO store_items (id,name,price,sizes,store_type,active) VALUES (42,'Shirt',10,'[\"M\",\"L\"]','public',1)")
    client = union_app.app.test_client()
    with client.session_transaction() as session:
        session.update(user_id=55,username='Test',role='member',status='active',user_type='member', password_version=union_app.session_password_version('x'))
    return client, connect


def test_signup_disabled_then_clears_decline(setup):
    client, connect = setup
    client.post('/members/events/signup', data={'event_id':'77'})
    with connect() as db:
        assert db.execute('SELECT COUNT(*) FROM event_signups').fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM event_declines').fetchone()[0] == 1
        db.execute('UPDATE events SET signup_enabled=1 WHERE id=77')
    client.post('/members/events/signup', data={'event_id':'77'})
    with connect() as db:
        assert db.execute('SELECT COUNT(*) FROM event_signups').fetchone()[0] == 1
        assert db.execute('SELECT COUNT(*) FROM event_declines').fetchone()[0] == 0


def test_rsvp_missing_parent(setup):
    client, connect = setup
    assert client.post('/family/events/99999/rsvp').status_code == 404
    with connect() as db:
        assert db.execute('SELECT COUNT(*) FROM family_event_rsvps').fetchone()[0] == 0


def test_checkout_validation_is_atomic_and_confirmation_canonical(setup):
    client, connect = setup
    data = {'name':'Test', 'email':'x@example.test', 'payment_method':'venmo'}
    line = {'item_id':'42','size':'M','quantity':1,'name':'Forged','price':0}
    data['items_json'] = json.dumps([line, dict(line, quantity=-1)])
    client.post('/store/order', data=data)
    with connect() as db:
        assert db.execute('SELECT COUNT(*) FROM store_orders').fetchone()[0] == 0
    data['items_json'] = json.dumps([line])
    result = client.post('/store/order', data=data)
    assert b'Shirt' in result.data and b'Forged' not in result.data and b'10.00' in result.data
    with connect() as db:
        assert db.execute('SELECT item_name, price FROM store_orders').fetchone()[:] == ('Shirt', 10)


def test_event_datetime_validation():
    assert union_app._valid_event_datetime('2028-02-29', '09:30')
    assert not union_app._valid_event_datetime('2027-02-29', '09:30')
    assert not union_app._valid_event_datetime('2028-02-29', '25:00')


def test_legacy_community_schema_migration_idempotent(setup, monkeypatch):
    _, connect = setup
    monkeypatch.setattr(union_app, 'get_db', connect)
    with connect() as db:
        db.execute("INSERT INTO family_community_events (title,event_date,created_by,user_type) VALUES ('Old','2099-01-01',55,'member')")
    union_app.run_migrations()
    union_app.run_migrations()
    with connect() as db:
        row = db.execute("SELECT category, created_by_type, created_by_id, created_by_name FROM family_community_events WHERE title='Old'").fetchone()
        assert tuple(row) == ('social', 'member', 55, 'Unknown')
        assert 'user_name' in {r['name'] for r in db.execute('PRAGMA table_info(family_event_rsvps)')}
        db.execute("UPDATE family_community_events SET created_by_type='family' WHERE title='Old'")
    union_app.run_migrations()
    with connect() as db:
        assert db.execute("SELECT created_by_type FROM family_community_events WHERE title='Old'").fetchone()[0] == 'family'


def test_photo_upload_validates_content_and_cleans_failed_insert(setup, tmp_path, monkeypatch):
    import io
    from PIL import Image
    client, connect = setup
    folder = tmp_path / 'photos'
    monkeypatch.setattr(union_app, 'MEMBER_UPLOAD_FOLDER', str(folder))
    monkeypatch.setattr(union_app, 'send_email', lambda *args: None)
    with connect() as db:
        db.execute("INSERT INTO member_photo_albums (id,name,status) VALUES (17,'Album','approved')")
    def photo():
        data = io.BytesIO()
        Image.new('RGB', (2, 2)).save(data, 'PNG')
        data.seek(0)
        return data
    client.post('/members/photos/upload', data={'album_id':'17', 'photo':(io.BytesIO(b'not an image'), 'bad.png')})
    assert not folder.exists() or not list(folder.iterdir())
    for _ in range(2):
        client.post('/members/photos/upload', data={'album_id':'17', 'photo':(photo(), 'same.png')})
    files = list(folder.iterdir())
    assert len(files) == 2 and files[0].name != files[1].name
    with connect() as db:
        assert db.execute('SELECT COUNT(*) FROM member_photos').fetchone()[0] == 2
        db.execute("CREATE TRIGGER fail_upload BEFORE INSERT ON member_photos BEGIN SELECT RAISE(ABORT, 'test'); END")
    client.post('/members/photos/upload', data={'album_id':'17', 'photo':(photo(), 'same.png')})
    assert len(list(folder.iterdir())) == 2


def test_family_store_accepts_only_visible_items(setup):
    client, connect = setup
    with connect() as db:
        db.execute("INSERT INTO store_items (id,name,price,store_type,active) VALUES (43,'Family item',5,'family',1)")
        db.execute("INSERT INTO store_items (id,name,price,store_type,active) VALUES (44,'Member item',5,'member',1)")
    data = {'name':'Test','email':'x@example.test','payment_method':'venmo'}
    data['items_json'] = json.dumps([{'item_id':'43','quantity':1}])
    assert b'Family item' in client.post('/family/store/order', data=data).data
    data['items_json'] = json.dumps([{'item_id':'44','quantity':1}])
    assert client.post('/family/store/order', data=data).status_code == 302
    with connect() as db:
        assert db.execute('SELECT COUNT(*) FROM store_orders').fetchone()[0] == 1


def test_member_deletion_cleans_dependents_after_commit(setup, tmp_path, monkeypatch):
    client, connect = setup
    monkeypatch.setattr(union_app, 'MEMBER_UPLOAD_FOLDER', str(tmp_path / 'photos'))
    monkeypatch.setattr(union_app, 'PROFILE_PHOTO_FOLDER', str(tmp_path / 'profiles'))
    monkeypatch.setattr(union_app, 'DISCUSSION_ATTACHMENTS_FOLDER', str(tmp_path / 'attachments'))
    for name in ('photos', 'profiles', 'attachments'):
        (tmp_path / name).mkdir()
    (tmp_path / 'photos' / 'owned.png').write_bytes(b'photo')
    (tmp_path / 'profiles' / 'profile.png').write_bytes(b'photo')
    (tmp_path / 'attachments' / 'comment.png').write_bytes(b'photo')
    with connect() as db:
        db.execute("UPDATE members SET role='super_admin' WHERE id=55")
        db.execute("INSERT INTO members (id,name,email,password,role,status,profile_photo) VALUES (56,'Deleted','del@example.test','x','member','active','profile.png')")
        db.execute("INSERT INTO discussion_posts (id,category_id,author_id,title,body) VALUES (10,1,56,'Post','body')")
        db.execute("INSERT INTO discussion_comments (id,post_id,author_id,body,image_filename) VALUES (11,10,55,'reply','comment.png')")
        db.execute("INSERT INTO discussion_reactions (post_id,comment_id,member_id,reaction_type) VALUES (10,11,55,'like')")
        db.execute("INSERT INTO member_photos (id,uploader_id,filename) VALUES (12,56,'owned.png')")
        db.execute("INSERT INTO photo_comments (photo_id,photo_type,commenter_id,comment) VALUES (12,'member',55,'reply')")
        db.execute("INSERT INTO event_declines (event_id,member_id) VALUES (77,56)")
        db.execute("UPDATE events SET created_by=56 WHERE id=77")
    assert client.post('/admin/members/delete', data={'member_id':'56'}).status_code == 302
    with connect() as db:
        for table in ('discussion_posts','discussion_comments','discussion_reactions','member_photos','photo_comments'):
            assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0
        assert db.execute('SELECT created_by FROM events WHERE id=77').fetchone()[0] is None
        assert db.execute('SELECT COUNT(*) FROM event_declines WHERE member_id=56').fetchone()[0] == 0
    assert not (tmp_path / 'photos' / 'owned.png').exists()
    assert not (tmp_path / 'profiles' / 'profile.png').exists()
    assert not (tmp_path / 'attachments' / 'comment.png').exists()
