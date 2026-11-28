import re
import sqlite3

import pytest

import app as union_app


@pytest.fixture
def setup_app(tmp_path, monkeypatch):
    path = tmp_path / 'events.db'
    db = sqlite3.connect(path)
    db.executescript('''
        CREATE TABLE members (id INTEGER PRIMARY KEY, name TEXT, role TEXT, status TEXT, password TEXT DEFAULT 'x');
        CREATE TABLE events (id INTEGER PRIMARY KEY, title TEXT, description TEXT, location TEXT,
            event_date TEXT, event_time TEXT, event_type TEXT, signup_enabled INTEGER,
            visibility TEXT, supplies TEXT);
        CREATE TABLE event_signups (id INTEGER PRIMARY KEY, event_id INTEGER, member_id INTEGER,
            note TEXT, UNIQUE(event_id, member_id));
        CREATE TABLE event_declines (id INTEGER PRIMARY KEY, event_id INTEGER, member_id INTEGER);
        CREATE TABLE event_messages (id INTEGER PRIMARY KEY, event_id INTEGER, author_id INTEGER,
            content TEXT, created_at TEXT);
        CREATE TABLE family_community_events (id INTEGER PRIMARY KEY, event_date TEXT);
        CREATE TABLE family_event_rsvps (id INTEGER PRIMARY KEY, event_id INTEGER, user_type TEXT, user_id INTEGER);
        INSERT INTO members (id,name,role,status) VALUES (1, 'Firefighter', 'member', 'active');
        INSERT INTO members (id,name,role,status) VALUES (2, 'Spouse', 'family', 'active');
        INSERT INTO members (id,name,role,status) VALUES (3, 'Suspended', 'family', 'suspended');
        INSERT INTO events VALUES (1, 'Shared event', 'Details', 'Park', '2099-01-01', '10:00', 'member', 1, 'member_portal,family_section', NULL);
        INSERT INTO events VALUES (2, 'Member secret', '', 'Station', '2099-01-01', '', 'member', 1, 'member_portal', NULL);
        INSERT INTO events VALUES (3, 'Closed signup', '', 'Park', '2099-01-01', '', 'member', 0, 'family_section', NULL);
        INSERT INTO event_signups (event_id, member_id, note) VALUES (1, 1, 'Member note');
        INSERT INTO event_declines (event_id, member_id) VALUES (1, 2);
    ''')
    db.commit()
    db.close()

    def connect():
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(union_app, 'get_db', connect)
    monkeypatch.setitem(union_app.app.config, 'WTF_CSRF_ENABLED', False)
    return union_app.app.test_client(), connect


def login(client, user_id=2):
    with client.session_transaction() as session:
        session['password_version'] = union_app.session_password_version('x')
        session.update(user_id=user_id, username='Test', role='family', status='active')


def test_signup_is_idempotent_and_shared_with_member_view(setup_app):
    client, connect = setup_app
    login(client)
    page = client.get('/family/events')
    assert b'Shared event' in page.data and b'Member secret' not in page.data
    assert b'/family/events/1/signup' in page.data
    assert b'/family/events/3/signup' not in page.data
    for _ in range(2):
        assert client.post('/family/events/1/signup', data={'note': ' Bringing food ', 'member_id': 1}).status_code == 302
    db = connect()
    assert [tuple(row) for row in db.execute('SELECT member_id, note FROM event_signups WHERE event_id=1 ORDER BY member_id')] == [(1, 'Member note'), (2, 'Bringing food')]
    assert db.execute('SELECT COUNT(*) FROM event_declines WHERE event_id=1 AND member_id=2').fetchone()[0] == 0
    db.close()
    assert b"You're signed up" in client.get('/family/events').data
    login(client, 1)
    response = client.get('/members/events/1')
    assert response.status_code == 200
    assert b'Spouse' in response.data and b'Bringing food' in response.data


def test_cancel_only_own_signup_even_when_disabled(setup_app):
    client, connect = setup_app
    login(client)
    client.post('/family/events/1/signup')
    db = connect()
    db.execute('UPDATE events SET signup_enabled=0 WHERE id=1')
    db.commit()
    db.close()
    assert b'/family/events/1/cancel' in client.get('/family/events').data
    client.post('/family/events/1/cancel', data={'member_id': 1})
    client.post('/family/events/1/cancel')
    db = connect()
    assert [row[0] for row in db.execute('SELECT member_id FROM event_signups WHERE event_id=1')] == [1]
    db.close()


def test_denied_visibility_disabled_anonymous_and_suspended(setup_app):
    client, connect = setup_app
    for action in ('signup', 'cancel'):
        assert client.post(f'/family/events/1/{action}').headers['Location'].endswith('/login')
    login(client)
    client.post('/family/events/2/signup')
    client.post('/family/events/3/signup')
    client.post('/family/events/2/cancel')
    login(client, 3)
    for action in ('signup', 'cancel'):
        assert client.post(f'/family/events/1/{action}').headers['Location'].endswith('/login')
    db = connect()
    assert [tuple(row) for row in db.execute('SELECT event_id, member_id FROM event_signups')] == [(1, 1)]
    db.close()


def test_forms_require_csrf(setup_app, monkeypatch):
    client, connect = setup_app
    login(client)
    monkeypatch.setitem(union_app.app.config, 'WTF_CSRF_ENABLED', True)
    assert client.post('/family/events/1/signup').status_code == 400
    page = client.get('/family/events')
    token = re.search(rb'name="csrf_token" value="([^"]+)"', page.data).group(1).decode()
    assert client.post('/family/events/1/signup', data={'csrf_token': token}).status_code == 302
    assert client.post('/family/events/1/cancel').status_code == 400
    assert client.post('/family/events/1/cancel', data={'csrf_token': token}).status_code == 302
