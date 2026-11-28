import os
import hashlib
import hmac
import json
import secrets
import sqlite3
import uuid
import smtplib
import threading
import time
import requests
from datetime import datetime, timedelta, date
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_from_directory, abort
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from PIL import Image, UnidentifiedImageError
from urllib.parse import urlparse
from db import get_db, init_db, close_request_connections
import firebase_admin
from firebase_admin import credentials, messaging as fcm_messaging

app = Flask(__name__)
app.teardown_request(close_request_connections)

@app.errorhandler(sqlite3.OperationalError)
def handle_sqlite_operational_error(error):
    # Extended result codes retain the primary result code in the low byte.
    code = getattr(error, 'sqlite_errorcode', None)
    if code is not None and (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return 'The database is busy. Please try again shortly.', 503, {'Retry-After': '10'}
    raise error

def load_signing_key():
    configured = os.environ.get('FLASK_SECRET_KEY')
    if configured:
        return configured
    # Atomic publication ensures all workers use one persistent, private key.
    directory = os.path.join(app.instance_path, 'security')
    os.makedirs(directory, mode=0o700, exist_ok=True)
    target = os.path.join(directory, 'signing-key')
    temporary = os.path.join(directory, '.signing-key-' + uuid.uuid4().hex)
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as output:
            output.write(secrets.token_hex(32))
        try:
            os.link(temporary, target)
        except FileExistsError:
            pass
        with open(target) as stored:
            key = stored.read().strip()
        if len(key) < 32:
            raise RuntimeError('Invalid signing key file')
        return key
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass

app.secret_key = load_signing_key()
app.config['WTF_CSRF_SECRET_KEY'] = app.secret_key
app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax')
csrf = CSRFProtect(app)

# Initialize Firebase Admin SDK
_firebase_initialized = False
def init_firebase():
    global _firebase_initialized
    if not _firebase_initialized:
        try:
            cred_path = os.path.join(os.path.dirname(__file__), 'firebase-service-account.json')
            cred = credentials.Certificate(cred_path)
            firebase_admin.initialize_app(cred)
            _firebase_initialized = True
            print("[Firebase] Admin SDK initialized")
        except Exception as e:
            print(f"[Firebase] Failed to initialize: {e}")

init_firebase()

@app.context_processor
def inject_notifications():
    if session.get('role') in ('admin', 'super_admin'):
        db = get_db()
        unread_contact = db.execute("SELECT COUNT(*) FROM contact_messages WHERE viewed_at IS NULL").fetchone()[0]
        pending_members = db.execute("SELECT COUNT(*) FROM members WHERE status = 'pending'").fetchone()[0]
        db.close()
        return {
            'unread_contact_count': unread_contact,
            'pending_member_count': pending_members,
            'total_notification_count': unread_contact + pending_members
        }
    return {'unread_contact_count': 0, 'pending_member_count': 0, 'total_notification_count': 0}

@app.context_processor
def inject_next_meeting():
    try:
        db = get_db()
        from datetime import date
        today = date.today().isoformat()
        meeting = db.execute(
            "SELECT * FROM general_meetings WHERE meeting_date >= ? ORDER BY meeting_date ASC, meeting_time ASC LIMIT 1",
            (today,)
        ).fetchone()
        db.close()
        return {'next_gm_meeting': dict(meeting) if meeting else None}
    except Exception:
        return {'next_gm_meeting': None}
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB max file size
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)

# Email configuration — Gmail SMTP
SMTP_HOST = os.environ.get('SMTP_HOST', 'smtp.gmail.com')
SMTP_PORT = int(os.environ.get('SMTP_PORT', '587'))
SMTP_USER = os.environ.get('SMTP_USER', '')
SMTP_PASSWORD = os.environ.get('SMTP_PASSWORD', '')
SMTP_FROM = os.environ.get('SMTP_FROM', '')
BASE_URL = os.environ.get('BASE_URL', 'https://www.local3494.org')

AGENTS_STATUS_FILE = "/home/reese/.openclaw/workspace/agents_status.json"
ALLOWED_EXTENSIONS = {'jpg', 'jpeg', 'png', 'gif'}
DOCUMENT_EXTENSIONS = {'pdf', 'doc', 'docx', 'xls', 'xlsx', 'png', 'jpg', 'jpeg', 'gif'}
DOCUMENT_MAX_BYTES = 10 * 1024 * 1024
STORAGE_QUOTA_BYTES = int(os.environ.get('PYTHONANYWHERE_STORAGE_QUOTA_BYTES', 5 * 1024 * 1024 * 1024))
STORAGE_WARNING_PERCENT = int(os.environ.get('STORAGE_WARNING_PERCENT', 80))
STORAGE_STATUS_CACHE_SECONDS = int(os.environ.get('STORAGE_STATUS_CACHE_SECONDS', 300))
_storage_status_cache = {'checked_at': 0, 'value': None}
STORAGE_SCAN_EXCLUDED_DIRS = {'.git', '.venv', 'venv', '__pycache__'}
PRIVATE_STORAGE = os.environ.get('PRIVATE_STORAGE', os.path.join(app.instance_path, 'private'))
UPLOAD_FOLDER = os.path.join(PRIVATE_STORAGE, 'images/family')
MEMBER_UPLOAD_FOLDER = os.path.join(PRIVATE_STORAGE, 'images/members')
PROFILE_PHOTO_FOLDER = os.path.join(PRIVATE_STORAGE, 'images/profiles')
DISCUSSION_ATTACHMENTS_FOLDER = os.path.join(PRIVATE_STORAGE, 'images/discussion_attachments')
FIREGROUND_STUDIO_FOLDER = os.path.join(os.path.dirname(__file__), 'member_tools/fireground_studio')
FIREGROUND_STUDIO_FILES = frozenset({
    'index.html',
    'style.css',
    'app.js',
    'model.js',
    'quality.js',
    'legacy-effects.js',
    'effects.js',
    'candidate.js',
    'demo.js',
})

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def _validated_photo(file):
    """Decode image content and generate an unguessable collision-resistant name."""
    if not file or not allowed_file(file.filename):
        raise ValueError('Only JPG, PNG, and GIF files are allowed.')
    try:
        with Image.open(file.stream) as image:
            image_format = image.format
            image.load()
        if image_format not in ('JPEG', 'PNG', 'GIF'):
            raise ValueError('Only JPG, PNG, and GIF files are allowed.')
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError('The photo could not be decoded.') from exc
    finally:
        file.stream.seek(0)
    return uuid.uuid4().hex + {'JPEG': '.jpg', 'PNG': '.png', 'GIF': '.gif'}[image_format]


def _remove_owned_photo(folder, filename):
    if filename and filename == os.path.basename(filename):
        try:
            os.remove(os.path.join(folder, filename))
        except FileNotFoundError:
            pass
        except OSError:
            app.logger.exception('Could not remove photo file')

def valid_http_url(value):
    try:
        parsed = urlparse(value)
        return parsed.scheme in ('http', 'https') and bool(parsed.netloc)
    except (TypeError, ValueError):
        return False

def directory_size_bytes(root_path):
    """Return app-owned storage usage without following symlinks."""
    total = 0
    try:
        for current_root, dirs, files in os.walk(root_path, followlinks=False):
            dirs[:] = [name for name in dirs if name not in STORAGE_SCAN_EXCLUDED_DIRS]
            for filename in files:
                path = os.path.join(current_root, filename)
                try:
                    if not os.path.islink(path):
                        total += os.path.getsize(path)
                except OSError:
                    continue
    except OSError:
        return 0
    return total

def get_storage_status(root_path=None, quota_bytes=None, warning_percent=None):
    """Build a non-blocking status based on files owned by this application."""
    quota = quota_bytes if quota_bytes is not None else STORAGE_QUOTA_BYTES
    threshold = warning_percent if warning_percent is not None else STORAGE_WARNING_PERCENT
    used = directory_size_bytes(root_path or app.root_path)
    percent = (used / quota * 100) if quota > 0 else 0
    return {
        'used_bytes': used,
        'quota_bytes': quota,
        'percent': percent,
        'warning': percent >= threshold,
        'threshold': threshold,
        'quota_gb': quota / (1024 ** 3),
    }

def get_cached_storage_status():
    """Avoid walking the application tree on every board-member page load."""
    now = time.monotonic()
    if (_storage_status_cache['value'] is None or
            now - _storage_status_cache['checked_at'] >= STORAGE_STATUS_CACHE_SECONDS):
        _storage_status_cache['value'] = get_storage_status()
        _storage_status_cache['checked_at'] = now
    return _storage_status_cache['value']

def get_profile_photo(member_id):
    """Jinja2 helper to get profile photo URL for a member"""
    if not member_id:
        return '/static/images/default-avatar.png'

    db = get_db()
    member = db.execute("SELECT profile_photo FROM members WHERE id = ?", (member_id,)).fetchone()
    db.close()

    if member and member['profile_photo']:
        return f'/static/images/profiles/{member["profile_photo"]}'
    return '/static/images/default-avatar.png'

@app.template_filter('friendly_time')
def friendly_time_filter(value):
    """Format a UTC datetime string into PST/PDT (America/Los_Angeles) time."""
    if not value:
        return ''
    try:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        dt = datetime.strptime(str(value)[:16], '%Y-%m-%d %H:%M')
        dt = dt.replace(tzinfo=timezone.utc).astimezone(ZoneInfo('America/Los_Angeles'))
        return dt.strftime('%b %-d, %Y · %-I:%M %p')
    except Exception:
        return str(value)[:16]

import markupsafe

@app.template_filter('highlight_mentions')
def highlight_mentions_filter(value):
    """Wrap @username in a styled span for visual highlighting."""
    import re
    if not value:
        return value
    escaped = markupsafe.escape(value)
    highlighted = re.sub(
        r'@(\w+)',
        r'<span class="mention-tag">@\1</span>',
        str(escaped)
    )
    return markupsafe.Markup(highlighted)

# Register Jinja2 global helpers
app.jinja_env.globals.update(get_profile_photo=get_profile_photo)

def send_email(to_email, subject, html_body):
    """
    Send an email via Gmail SMTP, or log to debug file if not configured.

    Args:
        to_email: Recipient email address
        subject: Email subject
        html_body: HTML body of the email

    Returns:
        True on success, False on failure (never raises)
    """
    try:
        if not SMTP_USER:
            # Dev fallback: log to file
            debug_log = '/tmp/union_email_debug.log'
            with open(debug_log, 'a') as f:
                f.write(f"\n{'='*60}\n")
                f.write(f"TO: {to_email}\n")
                f.write(f"SUBJECT: {subject}\n")
                f.write(f"TIMESTAMP: {datetime.now().isoformat()}\n")
                f.write(f"{'='*60}\n")
                f.write(html_body)
                f.write(f"\n\n")
            return True

        msg = MIMEMultipart('alternative')
        msg['Subject'] = subject
        msg['From'] = SMTP_FROM
        msg['To'] = to_email
        msg.attach(MIMEText(html_body, 'html'))

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.ehlo()
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)

        return True

    except Exception as e:
        print(f"[ERROR] Failed to send email to {to_email}: {str(e)}")
        return False

def update_agent_status(agent_id, status, result=None):
    """Update this agent's status in agents_status.json"""
    try:
        with open(AGENTS_STATUS_FILE, 'r') as f:
            data = json.load(f)
        for agent in data.get('agents', []):
            if agent['id'] == agent_id:
                agent['status'] = status
                if result:
                    agent['result'] = result
                if status in ('done', 'error'):
                    agent['finished'] = datetime.now().isoformat()[:19]
        with open(AGENTS_STATUS_FILE, 'w') as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass

# Helper functions for member auth and role checking
def require_login():
    """Check if user is logged in, redirect if not"""
    if 'user_id' not in session:
        flash('Please log in to access this page.', 'error')
        return False
    return True

def session_password_version(password_hash):
    return hmac.new(app.secret_key.encode(), password_hash.encode(), hashlib.sha256).hexdigest()

@app.before_request
def refresh_authenticated_member_role():
    if 'user_id' not in session:
        return
    db = None
    try:
        db = get_db()
        member = db.execute("SELECT role, status, password FROM members WHERE id = ?", (session['user_id'],)).fetchone()
        if not member or member['status'] != 'active' or not hmac.compare_digest(session.get('password_version', ''), session_password_version(member['password'])):
            session.clear()
            return
        role = member['role']
        values = dict(role=role, member_role=role, user_type='family' if role == 'family' else 'member', status=member['status'])
        for key, value in values.items():
            if session.get(key) != value:
                session[key] = value
    except Exception:
        session.clear()
        abort(503)
    finally:
        if db is not None:
            db.close()

@app.before_request
def guard_discussion_targets():
    endpoint = request.endpoint or ''
    family = {'view_discussion_post', 'add_discussion_comment', 'family_discussion_comments', 'delete_discussion_post', 'lock_discussion_post', 'delete_discussion_comment', 'renew_discussion_post', 'toggle_reaction'}
    member = {'view_member_discussion', 'add_member_discussion_comment', 'member_discussion_comments'}
    if endpoint not in family | member or 'user_id' not in session:
        return
    section = 'family' if endpoint in family else 'member'
    args = request.view_args or {}
    post_id, comment_id = args.get('post_id'), args.get('comment_id')
    if endpoint == 'toggle_reaction':
        data = request.get_json(silent=True) or {}
        post_id, comment_id = data.get('post_id'), data.get('comment_id')
        if bool(post_id) == bool(comment_id):
            abort(400)
    db = get_db()
    try:
        if comment_id is not None:
            row = db.execute("SELECT post_id FROM discussion_comments WHERE id = ? AND hidden = 0", (comment_id,)).fetchone()
            if not row:
                abort(404)
            post_id = row['post_id']
        if post_id is not None:
            write = endpoint in {'add_discussion_comment', 'add_member_discussion_comment', 'toggle_reaction', 'renew_discussion_post'}
            row = db.execute("SELECT p.locked FROM discussion_posts p JOIN discussion_categories c ON c.id = p.category_id WHERE p.id = ? AND c.section = ? AND p.hidden = 0 AND p.archived = 0", (post_id, section)).fetchone()
            if not row:
                abort(404)
            if write and row['locked']:
                abort(403)
    finally:
        db.close()

def remove_private_and_legacy(relative):
    # Database filenames are not trusted paths; only allowed relative roots are accepted.
    from werkzeug.utils import safe_join
    prefixes = ('documents/', 'images/family/', 'images/members/', 'images/profiles/', 'images/discussion_attachments/')
    if not any(relative.startswith(prefix) for prefix in prefixes):
        raise ValueError('invalid private file path')
    for root in (PRIVATE_STORAGE, os.path.join(app.root_path, 'static')):
        path = safe_join(root, relative)
        if path is None:
            raise ValueError('invalid private file path')
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


@app.before_request
def protect_private_static():
    path = request.path
    prefixes = ('documents/', 'images/family/', 'images/members/', 'images/profiles/', 'images/discussion_attachments/')
    if not path.startswith('/static/'):
        return
    relative = path[len('/static/'):]
    # Reject aliases before choosing a policy. Flask has already URL-decoded the
    # request path; never normalize away dot segments and then trust the original
    # prefix. This applies to public paths too, which might alias private files.
    parts = relative.split('/')
    if any(part in ('', '.', '..') for part in parts) or '\\' in relative:
        abort(404)
    def safe_static_path(root):
        root = os.path.abspath(root)
        current = root
        for part in parts:
            current = os.path.join(current, part)
            if os.path.islink(current):
                abort(404)
        if os.path.commonpath((os.path.realpath(root), os.path.realpath(current))) != os.path.realpath(root):
            abort(404)
    # Do not allow public static symlinks to point into protected storage either.
    safe_static_path(app.static_folder)
    if not any(relative.startswith(prefix) for prefix in prefixes):
        return
    safe_static_path(PRIVATE_STORAGE)
    safe_static_path(os.path.join(app.root_path, 'static'))
    if not session.get('user_id'):
        abort(401)
    if relative.startswith(('documents/', 'images/members/')) and session.get('role') == 'family':
        abort(403)
    name = relative.rsplit('/', 1)[-1]
    db = get_db()
    try:
        if relative.startswith(('images/family/', 'images/members/')):
            table = 'family_photos' if relative.startswith('images/family/') else 'member_photos'
            row = db.execute(f"SELECT status, uploader_id FROM {table} WHERE filename = ?", (name,)).fetchone()
            if not row or (row['status'] != 'approved' and row['uploader_id'] != session['user_id'] and session.get('role') not in ('admin', 'super_admin')):
                abort(404)
        elif relative.startswith('images/discussion_attachments/'):
            row = db.execute("""SELECT c.section FROM discussion_comments dc JOIN discussion_posts p ON p.id=dc.post_id JOIN discussion_categories c ON c.id=p.category_id WHERE dc.image_filename=? AND dc.hidden=0 AND p.hidden=0 AND p.archived=0""", (name,)).fetchone()
            if not row or (row['section'] == 'member' and session.get('role') == 'family'):
                abort(404)
        elif relative.startswith('images/profiles/'):
            if not db.execute("SELECT 1 FROM members WHERE profile_photo=?", (name,)).fetchone():
                abort(404)
    finally:
        db.close()
    # Legacy data is protected by this Flask route while awaiting migration.
    # Static web-server mappings MUST NOT bypass this guard.
    private_file = os.path.join(PRIVATE_STORAGE, relative)
    directory = PRIVATE_STORAGE if os.path.isfile(private_file) else os.path.join(app.root_path, 'static')
    response = send_from_directory(directory, relative, as_attachment=relative.startswith('documents/'))
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

@app.after_request
def security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault('Content-Security-Policy', "base-uri 'self'; object-src 'none'; frame-ancestors 'self'")
    response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000')
    return response

def get_member_role():
    """Get current member's role from session"""
    return session.get('role', 'member')

def is_board_member():
    """Check if current user is board_member, admin, or super_admin"""
    role = get_member_role()
    return role in ('board_member', 'admin', 'super_admin')

def get_member_id():
    """Get current member's ID from session"""
    return session.get('user_id', None)

def get_member_name():
    """Get current member's name from session"""
    return session.get('username', '')

def is_admin():
    """Check if current user is admin or super_admin"""
    role = get_member_role()
    return role in ('admin', 'super_admin')

def is_super_admin():
    """Check if current user is super_admin"""
    role = get_member_role()
    return role == 'super_admin'

def require_role(*allowed_roles):
    """Decorator to require specific roles"""
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if 'user_id' not in session:
                flash('Please log in to access this page.', 'error')
                return redirect(url_for('login'))
            if session.get('role') not in allowed_roles:
                flash('You do not have permission to access this page.', 'error')
                return redirect(url_for('members'))
            return f(*args, **kwargs)
        return decorated_function
    return decorator

def require_family_access():
    """Check if user can access family portal (any logged in user)"""
    if 'user_id' not in session:
        flash('Please log in to access the family portal.', 'error')
        return False
    return True

def require_member_access():
    """Check if user can access member portal (non-family users only)"""
    if 'user_id' not in session:
        flash('Please log in to access the member portal.', 'error')
        return False
    if session.get('role') == 'family':
        flash('Family members cannot access the member portal.', 'error')
        return False
    return True

def fireground_studio_response(filename):
    """Serve one reviewed simulator file with private, standalone-app headers."""
    response = send_from_directory(FIREGROUND_STUDIO_FOLDER, filename)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['Content-Security-Policy'] = (
        "default-src 'self' data: blob:; script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
        "img-src 'self' data: blob:; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'"
    )
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response

@app.get('/members/fireground-studio/')
def member_fireground_studio():
    if not require_member_access():
        return redirect(url_for('family_home') if session.get('role') == 'family' else url_for('login'))
    return fireground_studio_response('index.html')

@app.get('/members/fireground-studio/<path:filename>')
def member_fireground_studio_asset(filename):
    if not require_member_access():
        return redirect(url_for('family_home') if session.get('role') == 'family' else url_for('login'))
    if filename not in FIREGROUND_STUDIO_FILES or filename == 'index.html':
        abort(404)
    return fireground_studio_response(filename)

def get_member_visible_event(db, event_id):
    """Return an event only when it is intended for the member portal."""
    return db.execute("""
        SELECT * FROM events
        WHERE id = ?
          AND (visibility LIKE '%member_portal%' OR visibility LIKE '%public_homepage%')
    """, (event_id,)).fetchone()

# The checker shares the union member session and is unavailable to family accounts.
from timecard_checker import create_timecard_blueprint
app.register_blueprint(create_timecard_blueprint(require_member_access))

# Only these intentionally public pages are advertised to search engines.
PUBLIC_SEARCH_PAGES = {
    'index': ('Local 3494 | Home', 'News, events and information from Local 3494.', '/'),
    'about': ('About | Local 3494', 'Learn about Local 3494 and our community.', '/about'),
    'contact': ('Contact | Local 3494', 'Contact Local 3494 with questions or comments.', '/contact'),
    'events': ('Events | Local 3494', 'Explore public Local 3494 events.', '/events'),
    'store': ('Store | Local 3494', 'Browse the Local 3494 public store.', '/store'),
    'gallery': ('Gallery | Local 3494', 'Explore the Local 3494 public photo gallery.', '/gallery'),
}

@app.context_processor
def inject_public_seo():
    base = BASE_URL.rstrip('/')
    return {'public_seo': {key: (title, description, base + path)
                           for key, (title, description, path) in PUBLIC_SEARCH_PAGES.items()}}

@app.get('/robots.txt')
def robots_txt():
    return app.response_class('User-agent: *\nDisallow: /members\nDisallow: /family\nDisallow: /admin\nSitemap: ' + BASE_URL.rstrip('/') + '/sitemap.xml\n', mimetype='text/plain')

@app.get('/sitemap.xml')
def sitemap_xml():
    from xml.sax.saxutils import escape as xml_escape
    urls = ''.join('<url><loc>' + xml_escape(BASE_URL.rstrip('/') + page[2]) + '</loc></url>' for page in PUBLIC_SEARCH_PAGES.values())
    return app.response_class('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + urls + '</urlset>', mimetype='application/xml')

@app.route('/')
def index():
    db = get_db()
    from datetime import date
    today = date.today().isoformat()
    upcoming_events = db.execute(
        """SELECT * FROM events WHERE visibility LIKE '%public_homepage%' AND event_date >= ? ORDER BY event_date ASC LIMIT 3""",
        (today,)
    ).fetchall()
    db.close()
    return render_template('index.html', upcoming_events=[dict(e) for e in upcoming_events])

@app.route('/events')
def events():
    """Show public events on homepage (filtered by visibility)"""
    db = get_db()

    # Get events visible on public homepage (LIKE for comma-separated values)
    today = datetime.now().strftime('%Y-%m-%d')
    public_events = db.execute("""
        SELECT * FROM events 
        WHERE visibility LIKE '%public_homepage%' 
        AND event_date >= ?
        ORDER BY event_date ASC
    """, (today,)).fetchall()

    db.close()

    return render_template('events.html', events=[dict(e) for e in public_events])

# Shared across workers on this host. Keyed digests avoid storing account addresses or IPs.
def auth_attempt_allowed(scope, identity, limit, period=300):
    directory = os.path.join(app.instance_path, 'security')
    os.makedirs(directory, mode=0o700, exist_ok=True)
    path = os.path.join(directory, 'auth-throttle.sqlite')
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    key = hmac.new(app.secret_key.encode(), (scope + '\0' + identity).encode(), hashlib.sha256).hexdigest()
    db = sqlite3.connect(path, timeout=5)
    try:
        db.execute('CREATE TABLE IF NOT EXISTS attempts (key TEXT NOT NULL, at REAL NOT NULL)')
        db.execute('CREATE INDEX IF NOT EXISTS attempts_key_at ON attempts(key, at)')
        db.execute('BEGIN IMMEDIATE')
        now = time.time()
        db.execute('DELETE FROM attempts WHERE at < ?', (now - period,))
        count = db.execute('SELECT COUNT(*) FROM attempts WHERE key=?', (key,)).fetchone()[0]
        if count >= limit:
            db.commit()
            return False
        db.execute('INSERT INTO attempts VALUES (?,?)', (key, now))
        db.commit()
        return True
    finally:
        db.close()


def throttle_identity(value):
    # Do not trust arbitrary forwarded-IP headers; pair the peer with the account/token
    # to avoid locking out unrelated users behind the same proxy.
    return (request.remote_addr or 'unknown') + '\0' + value


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        if not auth_attempt_allowed('login', throttle_identity(email), 20):
            return 'Too many login attempts. Please try again later.', 429
        password = request.form.get('password', '').strip()
        db = get_db()
        user = db.execute("SELECT * FROM members WHERE LOWER(email)=?", (email,)).fetchone()
        # Handle both hashed and plaintext passwords (auto-upgrades plaintext on login)
        password_ok = False
        if user:
            try:
                password_ok = check_password_hash(user['password'], password)
            except Exception:
                password_ok = False
            if (not password_ok and user['password'] == password
                    and not user['password'].startswith(('scrypt:', 'pbkdf2:'))):
                # Plaintext match — upgrade to hashed
                password_ok = True
                db2 = get_db()
                upgraded_hash = generate_password_hash(password)
                db2.execute("UPDATE members SET password=? WHERE id=?", (upgraded_hash, user['id']))
                db2.commit()
                db2.close()
        db.close()
        if user and password_ok:
            # Check if member is active
            if user['status'] != 'active':
                flash('Your account is pending approval. Please contact your union representative.', 'error')
                return render_template('login.html')
            session.clear()
            session.permanent = True
            session['user_id'] = user['id']
            session['password_version'] = session_password_version(upgraded_hash if 'upgraded_hash' in locals() else user['password'])
            session['username'] = user['name']
            session['role'] = user['role']
            session['member_role'] = user['role']
            session['linked_member_id'] = user['linked_member_id']
            session['status'] = user['status']
            session['user_type'] = 'family' if user['role'] == 'family' else 'member'
            flash('Welcome back!', 'success')
            # Redirect family members to family portal, others to member portal
            if user['role'] == 'family':
                return redirect(url_for('family_home'))
            else:
                return redirect(url_for('members'))
        else:
            flash('Invalid email or password.', 'error')
    return render_template('login.html')

@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        if not auth_attempt_allowed('forgot', throttle_identity(email), 5):
            return 'Too many requests. Please try again later.', 429
        db = get_db()
        user = db.execute("SELECT * FROM members WHERE LOWER(email)=?", (email,)).fetchone()
        if user:
            # Prevent duplicate emails: skip if a valid token was already sent in the last 5 minutes
            recent = db.execute("""
                SELECT id FROM password_reset_tokens
                WHERE member_id = ? AND used = 0
                AND expires_at > datetime('now')
                AND created_at > datetime('now', '-5 minutes')
            """, (user['id'],)).fetchone()
            if recent:
                db.close()
                flash('If that email is in our system, you\'ll receive a reset link shortly.', 'success')
                return redirect(url_for('login'))
            token = secrets.token_urlsafe(32)
            expires_at = (datetime.utcnow() + timedelta(hours=1)).strftime('%Y-%m-%d %H:%M:%S')
            db.execute("INSERT INTO password_reset_tokens (member_id, token, expires_at) VALUES (?, ?, ?)",
                       (user['id'], token, expires_at))
            db.commit()
            reset_url = f"{BASE_URL}/reset-password/{token}"
            html_body = f"""
            <p>Hi {user['name']},</p>
            <p>You requested a password reset for your Local 3494 account.</p>
            <p><a href="{reset_url}">Click here to reset your password</a></p>
            <p>This link expires in 1 hour. If you didn't request this, you can ignore this email.</p>
            <p>— Local 3494</p>
            """
            send_email(user['email'], 'Password Reset — Local 3494', html_body)
        db.close()
        # Always show success (don't reveal if email exists)
        flash('If that email is in our system, you\'ll receive a reset link shortly.', 'success')
        return redirect(url_for('login'))
    return render_template('forgot_password.html')


@app.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    if request.method == 'POST' and not auth_attempt_allowed('reset', throttle_identity(token), 10):
        return 'Too many requests. Please try again later.', 429
    db = get_db()
    if request.method == 'POST':
        db.execute('BEGIN IMMEDIATE')
    row = db.execute("""
        SELECT prt.*, m.name FROM password_reset_tokens prt
        JOIN members m ON m.id = prt.member_id
        WHERE prt.token=? AND prt.used=0 AND prt.expires_at > datetime('now')
    """, (token,)).fetchone()
    if not row:
        db.close()
        flash('This reset link is invalid or has expired.', 'error')
        return redirect(url_for('login'))
    if request.method == 'POST':
        password = request.form.get('password', '').strip()
        password_confirm = request.form.get('password_confirm', '').strip()
        if not password or len(password) < 6:
            db.close()
            flash('Password must be at least 6 characters.', 'error')
            return render_template('reset_password.html', token=token)
        if password != password_confirm:
            db.close()
            flash('Passwords do not match.', 'error')
            return render_template('reset_password.html', token=token)
        db.execute("UPDATE members SET password=? WHERE id=?",
                   (generate_password_hash(password), row['member_id']))
        db.execute("UPDATE password_reset_tokens SET used=1 WHERE member_id=?", (row['member_id'],))
        db.commit()
        db.close()
        flash('Password updated! You can now log in.', 'success')
        return redirect(url_for('login'))
    db.close()
    return render_template('reset_password.html', token=token)

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('index'))

@app.route('/register', methods=['GET', 'POST'])
def register():
    """Member registration page"""
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '').strip()
        password_confirm = request.form.get('password_confirm', '').strip()
        
        # Validation
        if not all([name, email, password]):
            flash('Please fill in all required fields.', 'error')
            return render_template('register.html')
        
        if password != password_confirm:
            flash('Passwords do not match.', 'error')
            return render_template('register.html')
        
        if len(password) < 6:
            flash('Password must be at least 6 characters long.', 'error')
            return render_template('register.html')
        
        db = get_db()
        
        # Check if email already exists
        existing = db.execute("SELECT * FROM members WHERE email=?", (email,)).fetchone()
        if existing:
            flash('An account with this email already exists.', 'error')
            db.close()
            return render_template('register.html')
        
        # Insert new member with 'pending' status
        try:
            db.execute("""
                INSERT INTO members (name, email, password, role, status)
                VALUES (?, ?, ?, ?, ?)
            """, (name, email, generate_password_hash(password), 'member', 'pending'))
            db.commit()
            
            # Notify all super_admins of new registration
            try:
                admins = db.execute(
                    "SELECT id, email, name FROM members WHERE role = 'super_admin' AND status = 'active'"
                ).fetchall()
                for admin in admins:
                    admin_html = f"""
                    <html>
                    <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
                        <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
                            <h2 style="color: #B91C1C;">New Member Registration – Approval Needed</h2>
                            <p>Hello {admin['name']},</p>
                            <p><strong>{name}</strong> ({email}) has registered for Local 3494 and is pending your approval.</p>
                            <p style="margin-top: 20px;">
                                <a href="{BASE_URL}/admin?tab=pending" style="display: inline-block; background-color: #B91C1C; color: white; padding: 12px 30px; text-decoration: none; border-radius: 4px; font-weight: bold;">
                                    Review in Admin Panel
                                </a>
                            </p>
                            <p>—<br>Local 3494 Admin System</p>
                        </div>
                    </body>
                    </html>
                    """
                    send_email(
                        admin['email'],
                        f"New member registration: {name}",
                        admin_html
                    )
                    # Also send push notification to super_admin
                    send_push_to_user(
                        admin['id'],
                        '🔔 New Member Registration',
                        f"{name} has registered and is pending approval.",
                        url='/admin?tab=pending'
                    )
            except Exception:
                pass  # Don't block registration if notification fails
            
            db.close()
            flash('Registration successful! Your account is pending approval. Please check back soon.', 'success')
            return redirect(url_for('login'))
        except Exception as e:
            db.close()
            flash('An error occurred during registration. Please try again.', 'error')
            return render_template('register.html')

    return render_template('register.html')

@app.route('/members')
def members():
    if not require_member_access():
        return redirect(url_for('family_home') if session.get('role') == 'family' else url_for('login'))

    from datetime import date
    today = date.today().isoformat()
    db = get_db()
    upcoming_events = db.execute("""
        SELECT id, title, description, event_date, event_time, location, signup_enabled
        FROM events
        WHERE (visibility LIKE '%member_portal%' OR visibility LIKE '%public_homepage%')
          AND event_date >= ?
        ORDER BY event_date ASC
        LIMIT 6
    """, (today,)).fetchall()
    calendar_events = db.execute("""
        SELECT id, title, description, event_date, event_time, location, signup_enabled
        FROM events
        WHERE (visibility LIKE '%member_portal%' OR visibility LIKE '%public_homepage%')
          AND event_date >= ?
        ORDER BY event_date ASC
        LIMIT 120
    """, (today,)).fetchall()

    # Build recent activity feed from multiple sources
    recent_activity = []

    # 1. New events created
    try:
        events_created = db.execute("""
            SELECT e.id, e.title, e.created_at, m.name
            FROM events e
            LEFT JOIN members m ON e.created_by = m.id
            WHERE (e.visibility LIKE '%member_portal%' OR e.visibility LIKE '%public_homepage%')
            ORDER BY e.created_at DESC
            LIMIT 100
        """).fetchall()
        for row in events_created:
            recent_activity.append({
                'label': f"📅 New event: {row['title']}",
                'timestamp': row['created_at'],
                'url': f"/members/events/{row['id']}"
            })
    except Exception:
        pass

    # 2. Event signups
    try:
        signups = db.execute("""
            SELECT es.created_at, m.name, e.title, e.id
            FROM event_signups es
            LEFT JOIN members m ON es.member_id = m.id
            LEFT JOIN events e ON es.event_id = e.id
            WHERE (e.visibility LIKE '%member_portal%' OR e.visibility LIKE '%public_homepage%')
            ORDER BY es.created_at DESC
            LIMIT 100
        """).fetchall()
        for row in signups:
            recent_activity.append({
                'label': f"✅ {row['name']} signed up for {row['title']}",
                'timestamp': row['created_at'],
                'url': f"/members/events/{row['id']}"
            })
    except Exception:
        pass

    # 3. Event declines
    try:
        declines = db.execute("""
            SELECT ed.created_at, m.name, e.title, e.id
            FROM event_declines ed
            LEFT JOIN members m ON ed.member_id = m.id
            LEFT JOIN events e ON ed.event_id = e.id
            WHERE (e.visibility LIKE '%member_portal%' OR e.visibility LIKE '%public_homepage%')
            ORDER BY ed.created_at DESC
            LIMIT 100
        """).fetchall()
        for row in declines:
            recent_activity.append({
                'label': f"❌ {row['name']} can't make {row['title']}",
                'timestamp': row['created_at'],
                'url': f"/members/events/{row['id']}"
            })
    except Exception:
        pass

    # 4. Chat messages
    try:
        messages = db.execute("""
            SELECT cm.created_at, m.name, cm.message
            FROM chat_messages cm
            LEFT JOIN members m ON cm.member_id = m.id
            ORDER BY cm.created_at DESC
            LIMIT 100
        """).fetchall()
        for row in messages:
            msg_preview = row['message'][:60] + '...' if len(row['message']) > 60 else row['message']
            recent_activity.append({
                'label': f"💬 {row['name']}: {msg_preview}",
                'timestamp': row['created_at'],
                'url': '/members/chat'
            })
    except Exception:
        pass

    # 5. Photos uploaded
    try:
        photos = db.execute("""
            SELECT mp.created_at, m.name
            FROM member_photos mp
            LEFT JOIN members m ON mp.uploader_id = m.id
            WHERE mp.status = 'approved'
            ORDER BY mp.created_at DESC
            LIMIT 100
        """).fetchall()
        for row in photos:
            recent_activity.append({
                'label': f"📷 {row['name']} uploaded a photo",
                'timestamp': row['created_at'],
                'url': '/members/photos'
            })
    except Exception:
        pass

    # 6. Documents added
    try:
        documents = db.execute("""
            SELECT md.created_at, md.title, md.category, m.name
            FROM member_documents md
            LEFT JOIN members m ON md.added_by = m.id
            ORDER BY md.created_at DESC
            LIMIT 100
        """).fetchall()
        for row in documents:
            recent_activity.append({
                'label': f"📄 {row['title']} added to documents",
                'timestamp': row['created_at'],
                'url': ('/members/documents/union-meeting-minutes'
                        if row['category'] == 'union_meeting_minutes'
                        else '/members/documents')
            })
    except Exception:
        pass

    # 7. Discussion posts
    try:
        posts = db.execute("""
            SELECT dp.id, dp.created_at, dp.title, m.name
            FROM discussion_posts dp
            LEFT JOIN members m ON dp.author_id = m.id
            ORDER BY dp.created_at DESC
            LIMIT 100
        """).fetchall()
        for row in posts:
            title_preview = row['title'][:60] + '...' if len(row['title']) > 60 else row['title']
            recent_activity.append({
                'label': f"💬 {row['name']} posted: {title_preview}",
                'timestamp': row['created_at'],
                'url': f"/members/discussions/post/{row['id']}"
            })
    except Exception:
        pass

    # Sort by timestamp descending and take top 5
    recent_activity.sort(key=lambda x: x['timestamp'] if x['timestamp'] else '', reverse=True)
    recent_activity = recent_activity[:5]

    db.close()

    storage_status = None
    if session.get('role') in ('board_member', 'admin', 'super_admin'):
        storage_status = get_cached_storage_status()

    return render_template('members.html',
        logged_in=True,
        username=session.get('username', ''),
        role=session.get('role', 'member'),
        upcoming_events=[dict(e) for e in upcoming_events],
        calendar_events=[dict(e) for e in calendar_events],
        recent_activity=recent_activity,
        storage_status=storage_status)

@app.route('/members/useful-links')
def member_useful_links():
    if not require_member_access():
        return redirect(url_for('family_home') if session.get('role') == 'family' else url_for('login'))

    db = get_db()
    useful_links = db.execute("SELECT * FROM useful_links ORDER BY created_at DESC, id DESC").fetchall()
    db.close()
    return render_template('member_useful_links.html', useful_links=[dict(row) for row in useful_links], current_member_id=get_member_id())

@app.route('/members/useful-links/add', methods=['POST'])
def member_useful_link_add():
    if not require_member_access():
        return redirect(url_for('login'))
    title = request.form.get('title', '').strip()
    url = request.form.get('url', '').strip()
    description = request.form.get('description', '').strip()
    if not title or len(title) > 150 or not valid_http_url(url):
        flash('Enter a title and a valid http or https website address.', 'error')
        return redirect(url_for('member_useful_links'))
    db = get_db()
    db.execute("INSERT INTO useful_links (title, url, description, added_by) VALUES (?, ?, ?, ?)",
               (title, url, description[:500] or None, get_member_id()))
    db.commit(); db.close()
    flash('Website link added.', 'success')
    return redirect(url_for('member_useful_links'))

@app.route('/members/useful-links/<int:link_id>/edit', methods=['POST'])
def member_useful_link_edit(link_id):
    if not require_member_access():
        return redirect(url_for('login'))
    title = request.form.get('title', '').strip()
    url = request.form.get('url', '').strip()
    description = request.form.get('description', '').strip()
    if not title or len(title) > 150 or not valid_http_url(url):
        flash('Enter a title and a valid http or https website address.', 'error')
        return redirect(url_for('member_useful_links'))
    db = get_db(); row = db.execute("SELECT added_by FROM useful_links WHERE id=?", (link_id,)).fetchone()
    if not row or not (is_admin() or row['added_by'] == get_member_id()):
        db.close(); flash('You can only edit links you added.', 'error'); return redirect(url_for('member_useful_links'))
    db.execute("UPDATE useful_links SET title=?, url=?, description=? WHERE id=?", (title, url, description[:500] or None, link_id))
    db.commit(); db.close(); flash('Website link updated.', 'success')
    return redirect(url_for('member_useful_links'))

@app.route('/members/useful-links/<int:link_id>/delete', methods=['POST'])
def member_useful_link_delete(link_id):
    if not require_member_access():
        return redirect(url_for('login'))
    db = get_db(); row = db.execute("SELECT added_by FROM useful_links WHERE id=?", (link_id,)).fetchone()
    if not row or not (is_admin() or row['added_by'] == get_member_id()):
        db.close(); flash('You can only delete links you added.', 'error'); return redirect(url_for('member_useful_links'))
    db.execute("DELETE FROM useful_links WHERE id=?", (link_id,)); db.commit(); db.close()
    flash('Website link deleted.', 'success'); return redirect(url_for('member_useful_links'))

@app.route('/members/activity')
def member_activity():
    if not require_member_access():
        return redirect(url_for('login'))
    db = get_db()
    all_activity = []
    try:
        for row in db.execute("SELECT e.id, e.title, e.created_at FROM events e WHERE (e.visibility LIKE '%member_portal%' OR e.visibility LIKE '%public_homepage%') ORDER BY e.created_at DESC LIMIT 200").fetchall():
            all_activity.append({'label': f"📅 New event: {row['title']}", 'timestamp': row['created_at'], 'url': f"/members/events/{row['id']}"})
    except Exception: pass
    try:
        for row in db.execute("SELECT es.created_at, m.name, e.title, e.id FROM event_signups es LEFT JOIN members m ON es.member_id=m.id LEFT JOIN events e ON es.event_id=e.id WHERE (e.visibility LIKE '%member_portal%' OR e.visibility LIKE '%public_homepage%') ORDER BY es.created_at DESC LIMIT 200").fetchall():
            all_activity.append({'label': f"✅ {row['name']} signed up for {row['title']}", 'timestamp': row['created_at'], 'url': f"/members/events/{row['id']}"})
    except Exception: pass
    try:
        for row in db.execute("SELECT ed.created_at, m.name, e.title, e.id FROM event_declines ed LEFT JOIN members m ON ed.member_id=m.id LEFT JOIN events e ON ed.event_id=e.id WHERE (e.visibility LIKE '%member_portal%' OR e.visibility LIKE '%public_homepage%') ORDER BY ed.created_at DESC LIMIT 200").fetchall():
            all_activity.append({'label': f"❌ {row['name']} can't make {row['title']}", 'timestamp': row['created_at'], 'url': f"/members/events/{row['id']}"})
    except Exception: pass
    try:
        for row in db.execute("SELECT cm.created_at, m.name, cm.message FROM chat_messages cm LEFT JOIN members m ON cm.member_id=m.id ORDER BY cm.created_at DESC LIMIT 200").fetchall():
            preview = row['message'][:60] + '...' if len(row['message']) > 60 else row['message']
            all_activity.append({'label': f"💬 {row['name']}: {preview}", 'timestamp': row['created_at'], 'url': '/members/chat'})
    except Exception: pass
    try:
        for row in db.execute("SELECT mp.created_at, m.name FROM member_photos mp LEFT JOIN members m ON mp.uploader_id=m.id WHERE mp.status='approved' ORDER BY mp.created_at DESC LIMIT 200").fetchall():
            all_activity.append({'label': f"📷 {row['name']} uploaded a photo", 'timestamp': row['created_at'], 'url': '/members/photos'})
    except Exception: pass
    try:
        for row in db.execute("SELECT md.created_at, md.title, md.category, m.name FROM member_documents md LEFT JOIN members m ON md.added_by=m.id ORDER BY md.created_at DESC LIMIT 200").fetchall():
            document_url = ('/members/documents/union-meeting-minutes'
                            if row['category'] == 'union_meeting_minutes'
                            else '/members/documents')
            all_activity.append({'label': f"📄 {row['title']} added to documents", 'timestamp': row['created_at'], 'url': document_url})
    except Exception: pass
    try:
        for row in db.execute("SELECT dp.id, dp.created_at, dp.title, m.name FROM discussion_posts dp LEFT JOIN members m ON dp.author_id=m.id ORDER BY dp.created_at DESC LIMIT 200").fetchall():
            title_preview = row['title'][:60] + '...' if len(row['title']) > 60 else row['title']
            all_activity.append({'label': f"💬 {row['name']} posted: {title_preview}", 'timestamp': row['created_at'], 'url': f"/members/discussions/post/{row['id']}"})
    except Exception: pass
    db.close()
    all_activity.sort(key=lambda x: x['timestamp'] if x['timestamp'] else '', reverse=True)
    return render_template('member_activity.html', logged_in=True, username=session.get('username', ''), role=session.get('role', 'member'), all_activity=all_activity)


@app.route('/about')
def about():
    return render_template('about.html')

@app.route('/contact', methods=['GET', 'POST'])
def contact():
    if request.method == 'POST':
        # Honeypot check — bots fill this in, humans don't see it
        if request.form.get('website_url', ''):
            return render_template('contact.html', success=True)  # silently fake success
        
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip()
        phone = request.form.get('phone', '').strip()
        preferred_contact = request.form.get('preferred_contact', 'email')
        subject = request.form.get('subject', '').strip()
        message = request.form.get('message', '').strip()
        
        if not name or not email or not message:
            return render_template('contact.html', error='Please fill in all required fields.')
        
        db = get_db()
        db.execute("""
            INSERT INTO contact_messages (name, email, phone, preferred_contact, subject, message)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (name, email, phone, preferred_contact, subject, message))
        db.commit()
        db.close()
        return render_template('contact.html', success=True)

    return render_template('contact.html')

@app.route('/store')
def store():
    db = get_db()
    items = db.execute(
        "SELECT * FROM store_items WHERE store_type='public' AND active=1 ORDER BY id ASC"
    ).fetchall()
    db.close()
    items_list = [dict(item) for item in items]

    # Parse JSON sizes for template
    for item in items_list:
        if item['sizes']:
            try:
                item['sizes_list'] = json.loads(item['sizes'])
            except:
                item['sizes_list'] = []
        else:
            item['sizes_list'] = []

    return render_template('store.html', items=items_list)

def _submit_store_order(store_type, destination):
    name = request.form.get('name', '').strip()
    email = request.form.get('email', '').strip()
    phone = request.form.get('phone', '').strip()
    payment_method = request.form.get('payment_method', '').strip()
    try:
        items = json.loads(request.form.get('items_json', '[]'))
        if not name or not email or payment_method not in ('venmo', 'zelle'):
            raise ValueError('Please fill in all required fields and select a valid payment method.')
        if not isinstance(items, list) or not 1 <= len(items) <= 100:
            raise ValueError('Your order must contain between 1 and 100 items.')
        db = get_db()
        try:
            with db:
                db.execute('BEGIN IMMEDIATE')
                lines = []
                for item in items:
                    if not isinstance(item, dict):
                        raise ValueError('Invalid order item.')
                    item_id, quantity, size = item.get('item_id'), item.get('quantity'), item.get('size')
                    if isinstance(item_id, str) and item_id.isascii() and item_id.isdigit():
                        item_id = int(item_id)
                    if isinstance(item_id, bool) or not isinstance(item_id, int) or item_id <= 0:
                        raise ValueError('Invalid item.')
                    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 100:
                        raise ValueError('Quantity must be between 1 and 100.')
                    eligibility = {'public': " AND store_type='public'", 'family': " AND store_type IN ('public','family','members_family')", 'member': ''}[store_type]
                    detail = db.execute("SELECT * FROM store_items WHERE id=? AND active=1" + eligibility, (item_id,)).fetchone()
                    if not detail:
                        raise ValueError('An item is no longer available.')
                    sizes = json.loads(detail['sizes']) if detail['sizes'] else []
                    if not isinstance(sizes, list) or (sizes and size not in sizes) or (not sizes and size not in (None, '')):
                        raise ValueError('Invalid size for an item.')
                    lines.append((detail, size or None, quantity))
                order_ids = []
                for detail, size, quantity in lines:
                    cursor = db.execute("""INSERT INTO store_orders
                        (item_id, item_name, size, quantity, price, customer_name, customer_email, customer_phone, payment_method, order_status)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')""",
                        (detail['id'], detail['name'], size, quantity, detail['price'] * quantity, name, email, phone, payment_method))
                    order_ids.append(cursor.lastrowid)
                persisted = [db.execute('SELECT * FROM store_orders WHERE id=?', (order_id,)).fetchone() for order_id in order_ids]
                confirmation = [{'name': row['item_name'], 'size': row['size'], 'quantity': row['quantity'], 'price': row['price'] / row['quantity']} for row in persisted]
                total = sum(row['price'] for row in persisted)
        finally:
            db.close()
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        flash(str(exc) or 'Error processing order.', 'error')
        return redirect(url_for(destination))
    return render_template('store_confirmation.html', name=name, email=email, phone=phone,
        payment_method=payment_method, items=confirmation, total=total, order_ids=order_ids,
        pickup_location='Station 31' if store_type == 'member' else None)

@app.route('/store/order', methods=['POST'])
def store_order():
    return _submit_store_order('public', 'store')

@app.route('/gallery')
def gallery():
    db = get_db()
    images = db.execute(
        "SELECT * FROM gallery_images ORDER BY sort_order ASC, id ASC"
    ).fetchall()
    db.close()
    images_list = [dict(img) for img in images]
    return render_template('gallery.html', images=images_list)

@app.route('/family/store')
def family_store():
    """Family store with items for firefighter families"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    db = get_db()
    # Get items visible to family members (public + family-specific + members_family items)
    items = db.execute(
        "SELECT * FROM store_items WHERE store_type IN ('public', 'family', 'members_family') AND active=1 ORDER BY id ASC"
    ).fetchall()
    db.close()
    
    items_list = [dict(item) for item in items]
    
    # Parse JSON sizes for template
    for item in items_list:
        if item['sizes']:
            try:
                item['sizes_list'] = json.loads(item['sizes'])
            except:
                item['sizes_list'] = []
        else:
            item['sizes_list'] = []
    
    return render_template('family_store.html', items=items_list)

@app.route('/family/store/order', methods=['POST'])
def family_store_order():
    if not require_family_access():
        return redirect(url_for('login'))
    return _submit_store_order('family', 'family_store')

@app.route('/shift-calendar')
def shift_calendar():
    if 'user_id' not in session:
        flash('Please log in to view the shift calendar.', 'error')
        return redirect(url_for('login'))
    
    # Members see member-portal and public events; family accounts see public events only.
    db = get_db()
    today = datetime.now().strftime('%Y-%m-%d')
    if session.get('role') == 'family':
        events = db.execute(
            "SELECT * FROM events WHERE visibility LIKE '%public_homepage%' AND event_date >= ? ORDER BY event_date ASC",
            (today,)
        ).fetchall()
    else:
        events = db.execute("""
            SELECT * FROM events
            WHERE (visibility LIKE '%member_portal%' OR visibility LIKE '%public_homepage%')
              AND event_date >= ?
            ORDER BY event_date ASC
        """, (today,)).fetchall()
    db.close()
    
    # Convert to list of dicts for easier template access
    events_list = [dict(event) for event in events]
    
    return render_template('shift_calendar.html', events=events_list) if os.path.exists(os.path.join(app.template_folder, 'shift_calendar.html')) else render_template('members.html')

@app.route('/family/peer-support')
def family_peer_support():
    """Peer support resources for family members"""
    if not require_family_access():
        return redirect(url_for('login'))
    return render_template('family_peer_support.html')

# ========== PART B: Family Member Management ==========
@app.route('/members/family')
def members_family():
    """Manage family members linked to current user"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    if session.get('role') == 'family':
        flash('Family members cannot manage other family accounts.', 'error')
        return redirect(url_for('family_home'))
    
    db = get_db()
    member_id = get_member_id()
    
    # Get all family members linked to this user
    family_members = db.execute(
        "SELECT id, name, email FROM members WHERE linked_member_id=?",
        (member_id,)
    ).fetchall()
    
    # Get pending invitations
    pending_invitation = db.execute(
        "SELECT * FROM family_invitations WHERE firefighter_id=? AND status='pending'",
        (member_id,)
    ).fetchone()
    
    db.close()
    
    return render_template('members_family.html',
        family_members=[dict(m) for m in family_members],
        pending_invitation=dict(pending_invitation) if pending_invitation else None,
        username=get_member_name(),
        role=session.get('role', 'member'))

@app.route('/members/family/add', methods=['POST'])
def members_family_add():
    """Add a new family member linked to current user"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    if session.get('role') == 'family':
        flash('Family members cannot add other family accounts.', 'error')
        return redirect(url_for('family_home'))
    
    name = request.form.get('name', '').strip()
    email = request.form.get('email', '').strip()
    password = request.form.get('password', '').strip()
    
    # Validation
    if not all([name, email, password]):
        flash('Please fill in all required fields.', 'error')
        return redirect(url_for('members_family'))
    
    if len(password) < 6:
        flash('Password must be at least 6 characters long.', 'error')
        return redirect(url_for('members_family'))
    
    db = get_db()
    
    # Check if email already exists
    existing = db.execute("SELECT * FROM members WHERE email=?", (email,)).fetchone()
    if existing:
        flash('An account with this email already exists.', 'error')
        db.close()
        return redirect(url_for('members_family'))
    
    # Create new family member account
    try:
        db.execute("""
            INSERT INTO members (name, email, password, role, status, linked_member_id)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (name, email, generate_password_hash(password), 'family', 'pending', get_member_id()))
        db.commit()
        db.close()
        flash(f'Family member {name} added successfully!', 'success')
        return redirect(url_for('members_family'))
    except Exception as e:
        db.close()
        flash('An error occurred while adding the family member. Please try again.', 'error')
        return redirect(url_for('members_family'))

@app.route('/members/family/remove', methods=['POST'])
def members_family_remove():
    """Remove a family member"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    if session.get('role') == 'family':
        flash('Family members cannot remove other family accounts.', 'error')
        return redirect(url_for('family_home'))
    
    family_member_id = request.form.get('family_member_id', '').strip()
    
    if not family_member_id:
        flash('Invalid family member.', 'error')
        return redirect(url_for('members_family'))
    
    db = get_db()
    
    # Verify this family member belongs to the current user
    member = db.execute(
        "SELECT * FROM members WHERE id=? AND linked_member_id=?",
        (family_member_id, get_member_id())
    ).fetchone()
    
    if not member:
        flash('Family member not found.', 'error')
        db.close()
        return redirect(url_for('members_family'))
    
    # Delete the family member account
    db.execute("DELETE FROM members WHERE id=?", (family_member_id,))
    db.commit()
    db.close()
    
    flash(f'Family member removed.', 'success')
    return redirect(url_for('members_family'))


# ========== PHASE 3: New Email Invitation Routes ==========

@app.route('/members/family/invite', methods=['POST'])
def members_family_invite():
    """Send an email invitation for a spouse/partner to join"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    if session.get('role') == 'family':
        flash('Family members cannot invite other family accounts.', 'error')
        return redirect(url_for('family_home'))
    
    invitee_name = request.form.get('invitee_name', '').strip()
    invitee_email = request.form.get('invitee_email', '').strip()
    
    # Validation
    if not all([invitee_name, invitee_email]):
        flash('Please fill in all required fields.', 'error')
        return redirect(url_for('members_family'))
    
    db = get_db()
    member_id = get_member_id()
    
    # Check: Does this firefighter already have an active family account?
    active_family = db.execute(
        "SELECT id FROM members WHERE linked_member_id=? AND role='family' AND status='active'",
        (member_id,)
    ).fetchone()
    
    if active_family:
        flash('You already have an active family account linked. Only one family account per firefighter is allowed.', 'error')
        db.close()
        return redirect(url_for('members_family'))
    
    # Check: Does a pending invitation already exist?
    existing_invite = db.execute(
        "SELECT id, token FROM family_invitations WHERE firefighter_id=? AND status='pending'",
        (member_id,)
    ).fetchone()
    
    if existing_invite:
        # Resend email to existing invitation
        token = existing_invite['token']
        invitation = db.execute(
            "SELECT * FROM family_invitations WHERE id=?",
            (existing_invite['id'],)
        ).fetchone()
    else:
        # Create new invitation
        token = secrets.token_urlsafe(32)
        expires_at = (datetime.now() + timedelta(days=7)).isoformat()

        db.execute("""
            INSERT INTO family_invitations 
            (firefighter_id, invitee_name, invitee_email, token, status, expires_at)
            VALUES (?, ?, ?, ?, 'pending', ?)
        """, (member_id, invitee_name, invitee_email, token, expires_at))

        # Mark that this firefighter has a pending invite
        db.execute("UPDATE members SET has_family_invite=1 WHERE id=?", (member_id,))
        db.commit()
        
        invitation = db.execute(
            "SELECT * FROM family_invitations WHERE token=?",
            (token,)
        ).fetchone()
    
    # Send invitation email
    register_url = f"{BASE_URL}/family/register/{token}"
    html_body = f"""
    <html>
    <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
        <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
            <h2 style="color: #B91C1C;">Welcome to the Local 3494 Family Portal</h2>
            
            <p>Hello {invitee_name},</p>
            
            <p>You've been invited by your firefighter to join the <strong>Local 3494 Family Portal</strong>. 
            This is a private community where families can connect, share resources, discuss important topics, 
            and stay informed about union events and activities.</p>
            
            <p><strong>To complete your registration, click the button below:</strong></p>
            
            <div style="text-align: center; margin: 30px 0;">
                <a href="{register_url}" style="display: inline-block; background-color: #B91C1C; color: white; padding: 12px 30px; text-decoration: none; border-radius: 4px; font-weight: bold;">
                    Create Your Account
                </a>
            </div>
            
            <p style="font-size: 12px; color: #666;">Or copy and paste this link in your browser:<br>
            <code>{register_url}</code></p>
            
            <p style="font-size: 12px; color: #666;"><strong>This invitation expires in 7 days.</strong></p>
            
            <p>If you have any questions, please contact your firefighter.</p>
            
            <p>Welcome to the Local 3494 family!</p>
            
            <p>—<br>
            <strong>Local 3494 Family Portal</strong></p>
        </div>
    </body>
    </html>
    """
    
    send_email(
        invitee_email,
        "You're invited to join the Local 3494 Family Portal",
        html_body
    )
    
    flash(f'Invitation sent to {invitee_email}!', 'success')
    db.close()
    return redirect(url_for('members_family'))


@app.route('/members/family/invite/cancel', methods=['POST'])
def members_family_invite_cancel():
    """Cancel a pending invitation"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    if session.get('role') == 'family':
        flash('Family members cannot manage invitations.', 'error')
        return redirect(url_for('family_home'))
    
    invitation_id = request.form.get('invitation_id', '').strip()
    
    if not invitation_id:
        flash('Invalid invitation.', 'error')
        return redirect(url_for('members_family'))
    
    db = get_db()
    member_id = get_member_id()
    
    # Verify this invitation belongs to current user
    invitation = db.execute(
        "SELECT * FROM family_invitations WHERE id=? AND firefighter_id=?",
        (invitation_id, member_id)
    ).fetchone()
    
    if not invitation:
        flash('Invitation not found.', 'error')
        db.close()
        return redirect(url_for('members_family'))
    
    # Cancel the invitation
    db.execute("UPDATE family_invitations SET status='cancelled' WHERE id=?", (invitation_id,))
    
    # Reset has_family_invite flag
    db.execute("UPDATE members SET has_family_invite=0 WHERE id=?", (member_id,))
    db.commit()
    db.close()
    
    flash('Invitation cancelled.', 'success')
    return redirect(url_for('members_family'))


@app.route('/family/register/<token>', methods=['GET', 'POST'])
def family_register(token):
    """Registration page for invited family members"""
    db = get_db()
    
    # Look up invitation by token
    invitation = db.execute(
        "SELECT * FROM family_invitations WHERE token=?",
        (token,)
    ).fetchone()
    
    if not invitation:
        db.close()
        return render_template('family_register.html',
            error='This invitation is invalid or has expired.',
            token=token,
            invitation=None)
    
    if invitation['status'] != 'pending':
        db.close()
        return render_template('family_register.html',
            error='This invitation is invalid or has expired.',
            token=token,
            invitation=None)
    
    # Check if expired
    if datetime.fromisoformat(invitation['expires_at']) < datetime.now():
        db.execute("UPDATE family_invitations SET status='expired' WHERE id=?", (invitation['id'],))
        db.commit()
        db.close()
        return render_template('family_register.html',
            error='This invitation has expired. Please contact your firefighter for a new invitation.',
            token=token,
            invitation=None)
    
    if request.method == 'GET':
        # Show registration form pre-filled with invitation data
        db.close()
        return render_template('family_register.html',
            token=token,
            invitation=dict(invitation),
            error=None)
    
    # POST: Process registration — re-validate token expiration
    invitation = db.execute(
        "SELECT * FROM family_invitations WHERE token=? AND status='pending'",
        (token,)
    ).fetchone()
    if not invitation or datetime.fromisoformat(invitation['expires_at']) < datetime.now():
        db.close()
        return render_template('family_register.html',
            error='This invitation has expired. Please contact your firefighter for a new invitation.',
            token=token,
            invitation=None)

    name = request.form.get('name', '').strip()
    password = request.form.get('password', '').strip()
    password_confirm = request.form.get('password_confirm', '').strip()
    
    # Validation
    if not all([name, password, password_confirm]):
        db.close()
        flash('Please fill in all required fields.', 'error')
        return redirect(url_for('family_register', token=token))
    
    if password != password_confirm:
        db.close()
        flash('Passwords do not match.', 'error')
        return redirect(url_for('family_register', token=token))
    
    if len(password) < 6:
        db.close()
        flash('Password must be at least 6 characters long.', 'error')
        return redirect(url_for('family_register', token=token))
    
    # Check if email already exists
    existing = db.execute(
        "SELECT * FROM members WHERE email=?",
        (invitation['invitee_email'],)
    ).fetchone()

    if existing:
        db.close()
        flash('An account with this email already exists.', 'error')
        return redirect(url_for('family_register', token=token))
    
    try:
        # Create new family member account
        firefighter_id = invitation['firefighter_id']
        hashed_password = generate_password_hash(password)
        
        db.execute("""
            INSERT INTO members 
            (name, email, password, role, status, linked_member_id)
            VALUES (?, ?, ?, 'family', 'pending', ?)
        """, (name, invitation['invitee_email'], hashed_password, firefighter_id))
        
        # Mark invitation as accepted
        db.execute("UPDATE family_invitations SET status='accepted' WHERE id=?", (invitation['id'],))
        
        db.commit()
        
        # Get firefighter info for notification email
        firefighter = db.execute(
            "SELECT name, email FROM members WHERE id=?",
            (firefighter_id,)
        ).fetchone()
        
        # Get admin emails
        admins = db.execute(
            "SELECT email, name FROM members WHERE role IN ('admin', 'super_admin')"
        ).fetchall()
        
        db.close()
        
        # Send notification to firefighter
        firefighter_html = f"""
        <html>
        <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
            <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
                <h2 style="color: #B91C1C;">Family Member Registration Pending</h2>
                <p>Hello {firefighter['name']},</p>
                <p>Your family member <strong>{name}</strong> has registered for the Local 3494 Family Portal and is awaiting admin approval.</p>
                <p>Once approved, they'll be able to access the portal and connect with other families.</p>
                <p>—<br>Local 3494 Family Portal</p>
            </div>
        </body>
        </html>
        """
        
        send_email(
            firefighter['email'],
            f"Family member {name} has registered",
            firefighter_html
        )
        
        # Send notification to admins
        for admin in admins:
            admin_html = f"""
            <html>
            <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
                <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
                    <h2 style="color: #B91C1C;">New Family Member Registration - Approval Needed</h2>
                    <p>Hello {admin['name']},</p>
                    <p><strong>{name}</strong> has registered as a family member for firefighter <strong>{firefighter['name']}</strong> and needs your approval.</p>
                    <p>Please log in to the admin panel to review and approve the registration.</p>
                    <p>—<br>Local 3494 Admin System</p>
                </div>
            </body>
            </html>
            """
            
            send_email(
                admin['email'],
                f"New family member registration: {name}",
                admin_html
            )
        
        flash('Registration complete! Your account is pending admin approval.', 'success')
        return redirect(url_for('login'))
    
    except Exception as e:
        db.close()
        print(f"[ERROR] Family registration failed: {str(e)}")
        flash('An error occurred during registration. Please try again.', 'error')
        return redirect(url_for('family_register', token=token))


# ========== PART C: Family Portal Pages ==========
@app.route('/family')
def family_home():
    """Family portal home page"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    db = get_db()
    
    # Get next 3 upcoming public events
    from datetime import date
    today = date.today().isoformat()
    upcoming_events = db.execute(
        "SELECT * FROM events WHERE visibility LIKE '%family_section%' AND event_date >= ? ORDER BY event_date ASC LIMIT 3",
        (today,)
    ).fetchall()
    
    # Get trending discussions (5 most recently active)
    trending_discussions = db.execute("""
        SELECT dp.id, dp.title, dp.created_at, m.name as author_name, m.profile_photo, 
               dc.slug as category_slug,
               (SELECT COUNT(*) FROM discussion_comments WHERE post_id = dp.id AND hidden = 0) as comment_count
        FROM discussion_posts dp
        LEFT JOIN members m ON dp.author_id = m.id
        LEFT JOIN discussion_categories dc ON dp.category_id = dc.id
        WHERE dp.hidden = 0 AND dp.archived = 0 AND dc.section = 'family'
        ORDER BY dp.created_at DESC LIMIT 5
    """).fetchall()
    
    db.close()
    
    return render_template('family_home.html',
        username=session.get('username', ''),
        upcoming_events=[dict(e) for e in upcoming_events],
        trending_discussions=[dict(d) for d in trending_discussions],
        role=session.get('role', 'member'))

@app.route('/family/events')
def family_events():
    """Show events for family members (both union-posted and community events)"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    db = get_db()
    
    # Union-posted events visible in family section
    union_events = db.execute("""
        SELECT *, EXISTS(SELECT 1 FROM event_signups es
                         WHERE es.event_id = events.id AND es.member_id = ?) AS user_signed_up
        FROM events
        WHERE instr(',' || replace(COALESCE(visibility, ''), ' ', '') || ',', ',family_section,') > 0
        ORDER BY event_date ASC
    """, (session['user_id'],)).fetchall()
    
    # Community events created by family members or firefighters
    community_events = db.execute("""
        SELECT fce.*, 
               (SELECT COUNT(*) FROM family_event_rsvps WHERE event_id = fce.id) as rsvp_count
        FROM family_community_events fce
        ORDER BY fce.event_date ASC
    """).fetchall()
    
    # Get current user's RSVPs
    user_id = session.get('user_id')
    user_type = session.get('user_type', 'family')  # 'member' or 'family'
    user_rsvps = set()
    if user_id:
        rsvps = db.execute(
            "SELECT event_id FROM family_event_rsvps WHERE user_type = ? AND user_id = ?",
            (user_type, user_id)
        ).fetchall()
        user_rsvps = {r['event_id'] for r in rsvps}
    
    db.close()
    
    return render_template('family_events.html',
        union_events=[dict(e) for e in union_events],
        community_events=[dict(e) for e in community_events],
        user_rsvps=user_rsvps,
        username=session.get('username', ''),
        role=session.get('role', 'member'))

@app.route('/family/events/<int:event_id>/signup', methods=['POST'])
def family_union_event_signup(event_id):
    """Sign up the current user for an eligible family-visible union event."""
    if not require_family_access():
        return redirect(url_for('login'))

    db = get_db()
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute("SELECT 1 FROM members WHERE id=? AND status='active'", (session['user_id'],)).fetchone():
                flash('Your account is not active.', 'error')
                return redirect(url_for('login'))
            event = db.execute("""SELECT signup_enabled FROM events WHERE id=?
                AND instr(',' || replace(COALESCE(visibility, ''), ' ', '') || ',', ',family_section,') > 0""", (event_id,)).fetchone()
            if not event or not event['signup_enabled']:
                flash('Event not found or signup is unavailable.', 'error')
                return redirect(url_for('family_events'))
            user_id = session['user_id']
            db.execute('DELETE FROM event_declines WHERE event_id=? AND member_id=?', (event_id, user_id))
            db.execute("""INSERT INTO event_signups (event_id, member_id, note)
                SELECT ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM event_signups WHERE event_id=? AND member_id=?)""",
                (event_id, user_id, request.form.get('note', '').strip(), event_id, user_id))
    finally:
        db.close()
    flash('You are signed up for the event.', 'success')
    return redirect(url_for('family_events'))

@app.route('/family/events/<int:event_id>/cancel', methods=['POST'])
def family_union_event_cancel(event_id):
    """Cancel only the current user's signup for a family-visible event."""
    if not require_family_access():
        return redirect(url_for('login'))

    db = get_db()
    if not db.execute("SELECT 1 FROM members WHERE id = ? AND status = 'active'", (session['user_id'],)).fetchone():
        db.close()
        flash('Your account is not active.', 'error')
        return redirect(url_for('login'))
    event = db.execute("""
        SELECT id FROM events WHERE id = ?
        AND instr(',' || replace(COALESCE(visibility, ''), ' ', '') || ',', ',family_section,') > 0
    """, (event_id,)).fetchone()
    if not event:
        db.close()
        flash('Event not found.', 'error')
        return redirect(url_for('family_events'))
    db.execute("DELETE FROM event_signups WHERE event_id = ? AND member_id = ?",
               (event_id, session['user_id']))
    db.commit()
    db.close()
    flash('Your signup has been cancelled.', 'success')
    return redirect(url_for('family_events'))

def _valid_event_datetime(event_date, event_time):
    try:
        if len(event_date) != 10 or date.fromisoformat(event_date).isoformat() != event_date:
            return False
        if event_time and (len(event_time) != 5 or datetime.strptime(event_time, '%H:%M').strftime('%H:%M') != event_time):
            return False
        return True
    except ValueError:
        return False

@app.route('/family/events/create', methods=['POST'])
def family_event_create():
    """Create a community event (family or member)"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    title = request.form.get('title', '').strip()
    description = request.form.get('description', '').strip()
    event_date = request.form.get('event_date', '').strip()
    event_time = request.form.get('event_time', '').strip()
    location = request.form.get('location', '').strip()
    category = request.form.get('category', 'social').strip()
    
    if not title or not event_date:
        flash('Title and date are required.', 'error')
        return redirect(url_for('family_events'))
    
    user_id = session.get('user_id')
    username = session.get('username', 'Unknown')
    user_type = session.get('user_type', 'family')
    
    if not _valid_event_datetime(event_date, event_time):
        flash('Enter a valid date and time.', 'error')
        return redirect(url_for('family_events'))

    db = get_db()
    db.execute("""
        INSERT INTO family_community_events 
        (title, description, event_date, event_time, location, category, created_by_type, created_by_id, created_by_name)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (title, description, event_date, event_time or None, location or None, category, user_type, user_id, username))
    db.commit()
    
    # Send push notification for new community event
    send_push_notification('family_community_events', '📅 New Family Event', f"{username} created: {title}")
    
    db.close()
    
    flash('Event created!', 'success')
    return redirect(url_for('family_events'))

@app.route('/family/events/<int:event_id>/rsvp', methods=['POST'])
def family_event_rsvp(event_id):
    """Toggle RSVP for a community event"""
    if not require_family_access():
        return jsonify({'error': 'Unauthorized'}), 401
    
    user_id = session.get('user_id')
    user_type = session.get('user_type', 'family')
    username = session.get('username', 'Unknown')
    
    db = get_db()
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM family_community_events WHERE id=?', (event_id,)).fetchone():
                return jsonify({'error': 'Event not found'}), 404
            existing = db.execute("SELECT id FROM family_event_rsvps WHERE event_id=? AND user_type=? AND user_id=?", (event_id, user_type, user_id)).fetchone()
            if existing:
                db.execute('DELETE FROM family_event_rsvps WHERE id=?', (existing['id'],))
                action = 'removed'
            else:
                db.execute('INSERT INTO family_event_rsvps (event_id, user_type, user_id, user_name) VALUES (?, ?, ?, ?)', (event_id, user_type, user_id, username))
                action = 'added'
            count = db.execute('SELECT COUNT(*) FROM family_event_rsvps WHERE event_id=?', (event_id,)).fetchone()[0]
    finally:
        db.close()

    return jsonify({'action': action, 'count': count})

@app.route('/family/roster')
def family_roster():
    """Show department roster/directory for family members (with shift filtering)"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    # Get shift filter from query params
    shift_filter = request.args.get('shift', '')
    
    db = get_db()
    
    # Get all active firefighter members with their spouse info
    query = """
        SELECT m.id, m.name, m.rank, m.badge_number, m.profile_photo, m.shift,
               f.name as spouse_name, f.profile_photo as spouse_photo, f.id as spouse_id
        FROM members m
        LEFT JOIN members f ON f.linked_member_id = m.id AND f.role = 'family' AND f.status = 'active'
        WHERE m.role IN ('member', 'board_member', 'admin', 'super_admin')
        AND m.status = 'active'
    """
    
    params = []
    
    # Add shift filter if provided
    if shift_filter and shift_filter in ('A', 'B', 'C'):
        query += " AND m.shift = ?"
        params.append(shift_filter)
    
    query += " ORDER BY m.name"
    
    members = db.execute(query, params).fetchall()
    
    db.close()
    
    return render_template('family_roster.html',
        members=[dict(m) for m in members],
        shift_filter=shift_filter,
        username=session.get('username', ''),
        role=session.get('role', 'member'),
        current_user_id=session.get('user_id'),
        linked_member_id=session.get('linked_member_id'))

@app.route('/family/profile/update', methods=['POST'])
def family_profile_update():
    """Update a member or family member's profile from the family directory"""
    if not require_family_access():
        return jsonify({'success': False, 'error': 'Not logged in'}), 401
    
    member_id = request.form.get('member_id', type=int)
    name = request.form.get('name', '').strip()
    shift = request.form.get('shift', '').strip()
    
    if not member_id or not name:
        return jsonify({'success': False, 'error': 'Missing required fields'}), 400
    
    # Permission check: can only edit self or linked member
    user_id = session.get('user_id')
    linked_id = session.get('linked_member_id')
    if member_id != user_id and member_id != linked_id:
        return jsonify({'success': False, 'error': 'Permission denied'}), 403
    
    # Validate shift
    if shift and shift not in ('A', 'B', 'C'):
        shift = None
    
    db = get_db()
    db.execute(
        "UPDATE members SET name = ?, shift = ? WHERE id = ?",
        (name, shift or None, member_id)
    )
    db.commit()
    db.close()
    
    # Update session username if editing own record
    if member_id == user_id:
        session['username'] = name
    
    return jsonify({'success': True, 'name': name, 'shift': shift})

@app.route('/family/announcements')
def family_announcements():
    """Show family announcements"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    db = get_db()
    
    # Get all announcements sorted by date descending
    announcements = db.execute("""
        SELECT fa.id, fa.title, fa.content, fa.category, fa.created_at, m.name as author_name
        FROM family_announcements fa
        LEFT JOIN members m ON fa.author_id = m.id
        ORDER BY fa.created_at DESC
    """).fetchall()
    
    db.close()
    
    return render_template('family_announcements.html',
        announcements=[dict(a) for a in announcements],
        username=session.get('username', ''),
        role=session.get('role', 'member'),
        is_board=session.get('role') in ('board_member', 'admin', 'super_admin'))

@app.route('/family/announcements/post', methods=['POST'])
def family_announcements_post():
    """Post an announcement (board+ only)"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    if session.get('role') not in ('board_member', 'admin', 'super_admin'):
        flash('Only board members can post announcements.', 'error')
        return redirect(url_for('family_announcements'))
    
    title = request.form.get('title', '').strip()
    content = request.form.get('content', '').strip()
    category = request.form.get('category', 'general').strip()
    
    if not all([title, content]):
        flash('Please fill in all required fields.', 'error')
        return redirect(url_for('family_announcements'))
    
    if category not in ('birth', 'hire', 'promotion', 'general'):
        category = 'general'
    
    db = get_db()
    db.execute("""
        INSERT INTO family_announcements (title, content, category, author_id)
        VALUES (?, ?, ?, ?)
    """, (title, content, category, get_member_id()))
    db.commit()
    db.close()
    
    announcement_snippet = content[:100]
    send_push_notification('family_announcements', '📣 Family Announcement', announcement_snippet)
    
    flash('Announcement posted successfully!', 'success')
    return redirect(url_for('family_announcements'))

@app.route('/family/photos')
def family_photos():
    """Show family photo wall - only approved photos, organized by album"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    db = get_db()
    
    # Get selected album from query params (default to 'all')
    selected_album = request.args.get('album', 'all')
    
    # Get all approved albums with photo count
    albums = db.execute("""
        SELECT pa.id, pa.name, COUNT(fp.id) as photo_count
        FROM photo_albums pa
        LEFT JOIN family_photos fp ON pa.id = fp.album_id AND fp.status = 'approved'
        WHERE pa.status = 'approved'
        GROUP BY pa.id
        ORDER BY pa.created_at ASC
    """).fetchall()
    
    # Get approved photos, filtered by album if specified
    if selected_album == 'all':
        photos = db.execute("""
            SELECT fp.id, fp.filename, fp.caption, fp.created_at, fp.album_id,
                   m.name as uploader_name, pa.name as album_name, fp.uploader_id
            FROM family_photos fp
            LEFT JOIN members m ON fp.uploader_id = m.id
            LEFT JOIN photo_albums pa ON fp.album_id = pa.id
            WHERE fp.status = 'approved'
            ORDER BY fp.created_at DESC
        """).fetchall()
    else:
        try:
            album_id = int(selected_album)
            photos = db.execute("""
                SELECT fp.id, fp.filename, fp.caption, fp.created_at, fp.album_id,
                       m.name as uploader_name, pa.name as album_name, fp.uploader_id
                FROM family_photos fp
                LEFT JOIN members m ON fp.uploader_id = m.id
                LEFT JOIN photo_albums pa ON fp.album_id = pa.id
                WHERE fp.status = 'approved' AND fp.album_id = ?
                ORDER BY fp.created_at DESC
            """, (album_id,)).fetchall()
        except (ValueError, TypeError):
            photos = []
    
    # Get user's pending photos
    current_member_id = get_member_id()
    my_pending_photos = []
    if current_member_id:
        my_pending_photos = db.execute("""
            SELECT fp.id, fp.filename, fp.caption, fp.created_at, fp.album_id,
                   pa.name as album_name
            FROM family_photos fp
            LEFT JOIN photo_albums pa ON fp.album_id = pa.id
            WHERE fp.status = 'pending' AND fp.uploader_id = ?
            ORDER BY fp.created_at DESC
        """, (current_member_id,)).fetchall()
    
    # Get approved albums for dropdown in upload form
    approved_albums = db.execute("""
        SELECT id, name FROM photo_albums WHERE status = 'approved' ORDER BY name ASC
    """).fetchall()
    
    # Fetch comments for approved photos
    comments = db.execute("""
        SELECT pc.*, m.name as commenter_name 
        FROM photo_comments pc 
        JOIN members m ON pc.commenter_id = m.id 
        WHERE pc.photo_type = 'family'
        ORDER BY pc.created_at ASC
    """).fetchall()
    
    # Group comments by photo_id
    comments_by_photo = {}
    for comment in comments:
        photo_id = comment['photo_id']
        if photo_id not in comments_by_photo:
            comments_by_photo[photo_id] = []
        comments_by_photo[photo_id].append(dict(comment))
    
    db.close()
    
    return render_template('family_photos.html',
        photos=[dict(p) for p in photos],
        albums=[dict(a) for a in albums],
        approved_albums=[dict(a) for a in approved_albums],
        selected_album=selected_album,
        my_pending_photos=[dict(p) for p in my_pending_photos],
        current_member_id=current_member_id,
        comments_by_photo=comments_by_photo,
        username=session.get('username', ''),
        role=session.get('role', 'member'))

@app.route('/family/photos/upload', methods=['POST'])
def family_photos_upload():
    """Upload and immediately publish a photo to the family portal."""
    if not require_family_access():
        return redirect(url_for('login'))
    
    # Check if file is in request
    if 'photo' not in request.files:
        flash('No file selected.', 'error')
        return redirect(url_for('family_photos'))
    
    file = request.files['photo']
    caption = request.form.get('caption', '').strip()
    album_id = request.form.get('album_id', '1')
    
    if file.filename == '':
        flash('No file selected.', 'error')
        return redirect(url_for('family_photos'))
    
    if not allowed_file(file.filename):
        flash('Only JPG, PNG, and GIF files are allowed.', 'error')
        return redirect(url_for('family_photos'))
    
    try:
        album_id = int(album_id) if album_id else None
        filename = _validated_photo(file)
    except (ValueError, TypeError) as exc:
        flash(str(exc), 'error')
        return redirect(url_for('family_photos'))

    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    saved = False
    committed = False
    db = get_db()
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            if album_id is not None and not db.execute("SELECT 1 FROM photo_albums WHERE id=? AND status='approved'", (album_id,)).fetchone():
                raise ValueError('Album not found.')
            saved = True
            file.save(os.path.join(UPLOAD_FOLDER, filename))
            db.execute("INSERT INTO family_photos (uploader_id, filename, caption, album_id, status) VALUES (?, ?, ?, ?, 'approved')", (get_member_id(), filename, caption or None, album_id))
        committed = True

        # Send admin notification email about pending photo
        try:
            uploader_name = session.get('username', 'A family member')
            admin_html = f"""
            <html>
            <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
                <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
                    <h2 style="color: #B91C1C;">New Family Photo Published</h2>
                    <p>Hello Admin,</p>
                    <p><strong>{uploader_name}</strong> has published a photo to the family portal.</p>
                    <p style="margin-top: 20px;">
                        <a href="{BASE_URL}/admin?tab=photos" style="display: inline-block; background-color: #B91C1C; color: white; padding: 12px 30px; text-decoration: none; border-radius: 4px; font-weight: bold;">
                            View in Admin Panel
                        </a>
                    </p>
                    <p>—<br>Local 3494 Admin System</p>
                </div>
            </body>
            </html>
            """
            send_email('reese_joseph14@yahoo.com', 'New Family Photo Published', admin_html)
        except Exception as e:
            # Don't block the upload if email fails
            print(f"[WARNING] Failed to send admin notification for photo upload: {str(e)}")
        
        flash('Photo published!', 'success')
        return redirect(url_for('family_photos'))
    except Exception as e:
        if saved and not committed:
            _remove_owned_photo(UPLOAD_FOLDER, filename)
        flash('An error occurred while uploading the photo. Please try again.', 'error')
        return redirect(url_for('family_photos'))
    finally:
        db.close()

@app.route('/family/photos/albums')
def family_photo_albums():
    """Show all approved photo albums"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    db = get_db()
    
    # Get all approved albums with cover photo and count
    albums = db.execute("""
        SELECT pa.id, pa.name, pa.description, pa.created_by,
               (SELECT filename FROM family_photos WHERE album_id = pa.id AND status = 'approved' ORDER BY created_at ASC LIMIT 1) as cover_photo,
               COUNT(fp.id) as photo_count
        FROM photo_albums pa
        LEFT JOIN family_photos fp ON pa.id = fp.album_id AND fp.status = 'approved'
        WHERE pa.status = 'approved'
        GROUP BY pa.id
        ORDER BY pa.name ASC
    """).fetchall()
    
    db.close()
    
    return render_template('family_photo_albums.html',
        albums=[dict(a) for a in albums],
        current_member_id=get_member_id(),
        username=session.get('username', ''),
        role=session.get('role', 'member'))

@app.route('/family/photos/album/request', methods=['POST'])
def request_new_album():
    """Request a new photo album"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    name = request.form.get('name', '').strip()
    description = request.form.get('description', '').strip()
    
    if not name:
        flash('Album name is required.', 'error')
        return redirect(url_for('family_photo_albums'))
    
    db = get_db()
    db.execute("""
        INSERT INTO photo_albums (name, description, created_by, status)
        VALUES (?, ?, ?, 'approved')
    """, (name, description if description else None, get_member_id()))
    db.commit()
    
    # Send admin notification email about pending album request
    try:
        requester_name = session.get('username', 'A family member')
        admin_html = f"""
        <html>
        <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
            <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
                <h2 style="color: #B91C1C;">New Family Album Published</h2>
                <p>Hello Admin,</p>
                <p><strong>{requester_name}</strong> published a new photo album titled "<strong>{name}</strong>".</p>
                <p style="margin-top: 20px;">
                    <a href="{BASE_URL}/admin?tab=album" style="display: inline-block; background-color: #B91C1C; color: white; padding: 12px 30px; text-decoration: none; border-radius: 4px; font-weight: bold;">
                        View in Admin Panel
                    </a>
                </p>
                <p>—<br>Local 3494 Admin System</p>
            </div>
        </body>
        </html>
        """
        send_email('reese_joseph14@yahoo.com', 'New Family Album Published', admin_html)
    except Exception as e:
        # Don't block the request if email fails
        print(f"[WARNING] Failed to send admin notification for album request: {str(e)}")
    
    db.close()
    
    flash('Album created!', 'success')
    return redirect(url_for('family_photo_albums'))

@app.route('/family/photos/<int:photo_id>/delete', methods=['POST'])
def family_photo_delete(photo_id):
    """Delete a family photo (owner or admin only)"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    db = get_db()
    photo = db.execute("SELECT * FROM family_photos WHERE id = ?", (photo_id,)).fetchone()
    
    if not photo:
        flash('Photo not found.', 'error')
        db.close()
        return redirect(url_for('family_photos'))
    
    current_member_id = get_member_id()
    is_owner = photo['uploader_id'] == current_member_id
    is_admin = session.get('role') in ['admin', 'super_admin']
    
    if not (is_owner or is_admin):
        flash('You do not have permission to delete this photo.', 'error')
        db.close()
        return redirect(url_for('family_photos'))
    
    # Delete file from disk
    remove_private_and_legacy('images/family/' + photo['filename'])
    
    # Delete from database
    db.execute("DELETE FROM family_photos WHERE id = ?", (photo_id,))
    db.commit()
    db.close()
    
    flash('Photo deleted.', 'success')
    return redirect(url_for('family_photos'))

@app.route('/family/photos/<int:photo_id>/comment', methods=['POST'])
def family_photo_comment(photo_id):
    """Add a comment to a family photo"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    comment_text = request.form.get('comment', '').strip()
    
    if not comment_text:
        flash('Comment cannot be empty.', 'error')
        return redirect(url_for('family_photos'))
    
    if len(comment_text) > 500:
        flash('Comment is too long (max 500 characters).', 'error')
        return redirect(url_for('family_photos'))
    
    db = get_db()
    
    # Check if photo exists and is approved
    photo = db.execute("SELECT * FROM family_photos WHERE id = ? AND status = 'approved'", (photo_id,)).fetchone()
    if not photo:
        flash('Photo not found or not approved.', 'error')
        db.close()
        return redirect(url_for('family_photos'))
    
    db.execute("""
        INSERT INTO photo_comments (photo_id, photo_type, commenter_id, comment)
        VALUES (?, ?, ?, ?)
    """, (photo_id, 'family', get_member_id(), comment_text))
    db.commit()
    db.close()
    
    flash('Comment posted!', 'success')
    return redirect(url_for('family_photos'))

# Member Photo Routes

@app.route('/members/photos')
def member_photos_page():
    """Show member photo wall - only approved photos, organized by album"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    db = get_db()
    
    # Get selected album from query params (default to 'all')
    selected_album = request.args.get('album', 'all')
    
    # Get all approved albums with photo count
    albums = db.execute("""
        SELECT mpa.id, mpa.name, COUNT(mp.id) as photo_count
        FROM member_photo_albums mpa
        LEFT JOIN member_photos mp ON mpa.id = mp.album_id AND mp.status = 'approved'
        WHERE mpa.status = 'approved'
        GROUP BY mpa.id
        ORDER BY mpa.created_at ASC
    """).fetchall()
    
    # Get approved photos, filtered by album if specified
    if selected_album == 'all':
        photos = db.execute("""
            SELECT mp.id, mp.filename, mp.caption, mp.created_at, mp.album_id,
                   m.name as uploader_name, mpa.name as album_name, mp.uploader_id
            FROM member_photos mp
            LEFT JOIN members m ON mp.uploader_id = m.id
            LEFT JOIN member_photo_albums mpa ON mp.album_id = mpa.id
            WHERE mp.status = 'approved'
            ORDER BY mp.created_at DESC
        """).fetchall()
    else:
        try:
            album_id = int(selected_album)
            photos = db.execute("""
                SELECT mp.id, mp.filename, mp.caption, mp.created_at, mp.album_id,
                       m.name as uploader_name, mpa.name as album_name, mp.uploader_id
                FROM member_photos mp
                LEFT JOIN members m ON mp.uploader_id = m.id
                LEFT JOIN member_photo_albums mpa ON mp.album_id = mpa.id
                WHERE mp.status = 'approved' AND mp.album_id = ?
                ORDER BY mp.created_at DESC
            """, (album_id,)).fetchall()
        except (ValueError, TypeError):
            photos = []
    
    # Get user's pending photos
    current_member_id = get_member_id()
    my_pending_photos = []
    if current_member_id:
        my_pending_photos = db.execute("""
            SELECT mp.id, mp.filename, mp.caption, mp.created_at, mp.album_id,
                   mpa.name as album_name
            FROM member_photos mp
            LEFT JOIN member_photo_albums mpa ON mp.album_id = mpa.id
            WHERE mp.status = 'pending' AND mp.uploader_id = ?
            ORDER BY mp.created_at DESC
        """, (current_member_id,)).fetchall()
    
    # Get approved albums for dropdown in upload form
    approved_albums = db.execute("""
        SELECT id, name FROM member_photo_albums WHERE status = 'approved' ORDER BY name ASC
    """).fetchall()
    
    # Fetch comments for approved photos
    comments = db.execute("""
        SELECT pc.*, m.name as commenter_name 
        FROM photo_comments pc 
        JOIN members m ON pc.commenter_id = m.id 
        WHERE pc.photo_type = 'member'
        ORDER BY pc.created_at ASC
    """).fetchall()
    
    # Group comments by photo_id
    comments_by_photo = {}
    for comment in comments:
        photo_id = comment['photo_id']
        if photo_id not in comments_by_photo:
            comments_by_photo[photo_id] = []
        comments_by_photo[photo_id].append(dict(comment))
    
    db.close()
    
    return render_template('member_photos.html',
        photos=[dict(p) for p in photos],
        albums=[dict(a) for a in albums],
        approved_albums=[dict(a) for a in approved_albums],
        selected_album=selected_album,
        my_pending_photos=[dict(p) for p in my_pending_photos],
        current_member_id=current_member_id,
        comments_by_photo=comments_by_photo,
        username=session.get('username', ''),
        role=session.get('role', 'member'))

@app.route('/members/photos/upload', methods=['POST'])
def member_photos_upload():
    """Upload and immediately publish a photo to the member portal."""
    if not require_member_access():
        return redirect(url_for('login'))
    
    # Check if file is in request
    if 'photo' not in request.files:
        flash('No file selected.', 'error')
        return redirect(url_for('member_photos_page'))
    
    file = request.files['photo']
    caption = request.form.get('caption', '').strip()
    album_id = request.form.get('album_id', None)
    
    if file.filename == '':
        flash('No file selected.', 'error')
        return redirect(url_for('member_photos_page'))
    
    if not allowed_file(file.filename):
        flash('Only JPG, PNG, and GIF files are allowed.', 'error')
        return redirect(url_for('member_photos_page'))
    
    try:
        album_id = int(album_id) if album_id else None
        filename = _validated_photo(file)
    except (ValueError, TypeError) as exc:
        flash(str(exc), 'error')
        return redirect(url_for('member_photos_page'))

    os.makedirs(MEMBER_UPLOAD_FOLDER, exist_ok=True)
    saved = False
    committed = False
    db = get_db()
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            if album_id is not None and not db.execute("SELECT 1 FROM member_photo_albums WHERE id=? AND status='approved'", (album_id,)).fetchone():
                raise ValueError('Album not found.')
            saved = True
            file.save(os.path.join(MEMBER_UPLOAD_FOLDER, filename))
            db.execute("INSERT INTO member_photos (uploader_id, filename, caption, album_id, status) VALUES (?, ?, ?, ?, 'approved')", (get_member_id(), filename, caption or None, album_id))
        committed = True

        # Send admin notification email about pending photo
        try:
            uploader_name = session.get('username', 'A member')
            admin_html = f"""
            <html>
            <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
                <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
                    <h2 style="color: #B91C1C;">New Member Photo Published</h2>
                    <p>Hello Admin,</p>
                    <p><strong>{uploader_name}</strong> has published a photo to the member portal.</p>
                    <p style="margin-top: 20px;">
                        <a href="{BASE_URL}/admin/member-photos/queue" style="display: inline-block; background-color: #B91C1C; color: white; padding: 12px 30px; text-decoration: none; border-radius: 4px; font-weight: bold;">
                            View in Admin Panel
                        </a>
                    </p>
                    <p>—<br>Local 3494 Admin System</p>
                </div>
            </body>
            </html>
            """
            send_email('reese_joseph14@yahoo.com', 'New Member Photo Published', admin_html)
        except Exception as e:
            # Don't block the upload if email fails
            print(f"[WARNING] Failed to send admin notification for member photo upload: {str(e)}")
        
        flash('Photo published!', 'success')
        return redirect(url_for('member_photos_page'))
    except Exception as e:
        if saved and not committed:
            _remove_owned_photo(MEMBER_UPLOAD_FOLDER, filename)
        flash('An error occurred while uploading the photo. Please try again.', 'error')
        return redirect(url_for('member_photos_page'))
    finally:
        db.close()

@app.route('/members/photos/<int:photo_id>/delete', methods=['POST'])
def member_photo_delete(photo_id):
    """Delete a member photo (owner or admin only)"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    db = get_db()
    photo = db.execute("SELECT * FROM member_photos WHERE id = ?", (photo_id,)).fetchone()
    
    if not photo:
        flash('Photo not found.', 'error')
        db.close()
        return redirect(url_for('member_photos_page'))
    
    current_member_id = get_member_id()
    is_owner = photo['uploader_id'] == current_member_id
    is_admin = session.get('role') in ['admin', 'super_admin']
    
    if not (is_owner or is_admin):
        flash('You do not have permission to delete this photo.', 'error')
        db.close()
        return redirect(url_for('member_photos_page'))
    
    # Delete file from disk
    remove_private_and_legacy('images/members/' + photo['filename'])
    
    # Delete from database
    db.execute("DELETE FROM member_photos WHERE id = ?", (photo_id,))
    db.commit()
    db.close()
    
    flash('Photo deleted.', 'success')
    return redirect(url_for('member_photos_page'))

@app.route('/members/photos/<int:photo_id>/comment', methods=['POST'])
def member_photo_comment(photo_id):
    """Add a comment to a member photo"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    comment_text = request.form.get('comment', '').strip()
    
    if not comment_text:
        flash('Comment cannot be empty.', 'error')
        return redirect(url_for('member_photos_page'))
    
    if len(comment_text) > 500:
        flash('Comment is too long (max 500 characters).', 'error')
        return redirect(url_for('member_photos_page'))
    
    db = get_db()
    
    # Check if photo exists and is approved
    photo = db.execute("SELECT * FROM member_photos WHERE id = ? AND status = 'approved'", (photo_id,)).fetchone()
    if not photo:
        flash('Photo not found or not approved.', 'error')
        db.close()
        return redirect(url_for('member_photos_page'))
    
    db.execute("""
        INSERT INTO photo_comments (photo_id, photo_type, commenter_id, comment)
        VALUES (?, ?, ?, ?)
    """, (photo_id, 'member', get_member_id(), comment_text))
    db.commit()
    db.close()
    
    flash('Comment posted!', 'success')
    return redirect(url_for('member_photos_page'))

@app.route('/members/photos/albums')
def member_photo_albums_page():
    """Show all approved member photo albums"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    db = get_db()
    
    # Get all approved albums with cover photo and count
    albums = db.execute("""
        SELECT mpa.id, mpa.name, mpa.description, mpa.created_by,
               (SELECT filename FROM member_photos WHERE album_id = mpa.id AND status = 'approved' ORDER BY created_at ASC LIMIT 1) as cover_photo,
               COUNT(mp.id) as photo_count
        FROM member_photo_albums mpa
        LEFT JOIN member_photos mp ON mpa.id = mp.album_id AND mp.status = 'approved'
        WHERE mpa.status = 'approved'
        GROUP BY mpa.id
        ORDER BY mpa.name ASC
    """).fetchall()
    
    db.close()
    
    return render_template('member_photo_albums.html',
        albums=[dict(a) for a in albums],
        current_member_id=get_member_id(),
        username=session.get('username', ''),
        role=session.get('role', 'member'))

@app.route('/members/photos/album/request', methods=['POST'])
def member_request_new_album():
    """Request a new member photo album"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    name = request.form.get('name', '').strip()
    description = request.form.get('description', '').strip()
    
    if not name:
        flash('Album name is required.', 'error')
        return redirect(url_for('member_photos_page'))
    
    db = get_db()
    db.execute("""
        INSERT INTO member_photo_albums (name, description, created_by, status)
        VALUES (?, ?, ?, 'approved')
    """, (name, description if description else None, get_member_id()))
    db.commit()
    
    # Send admin notification email about pending album request
    try:
        requester_name = session.get('username', 'A member')
        admin_html = f"""
        <html>
        <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
            <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
                <h2 style="color: #B91C1C;">New Member Album Published</h2>
                <p>Hello Admin,</p>
                <p><strong>{requester_name}</strong> published a new photo album titled "<strong>{name}</strong>".</p>
                <p style="margin-top: 20px;">
                    <a href="{BASE_URL}/admin/member-photos/albums" style="display: inline-block; background-color: #B91C1C; color: white; padding: 12px 30px; text-decoration: none; border-radius: 4px; font-weight: bold;">
                        View in Admin Panel
                    </a>
                </p>
                <p>—<br>Local 3494 Admin System</p>
            </div>
        </body>
        </html>
        """
        send_email('reese_joseph14@yahoo.com', 'New Member Album Published', admin_html)
    except Exception as e:
        # Don't block the request if email fails
        print(f"[WARNING] Failed to send admin notification for member album request: {str(e)}")
    
    db.close()
    
    flash('Album created!', 'success')
    return redirect(url_for('member_photos_page'))

def _delete_album_with_photos(db, album_table, photo_table, upload_folder, album_id):
    photos = db.execute(f"SELECT filename FROM {photo_table} WHERE album_id=?", (album_id,)).fetchall()
    for photo in photos:
        prefix = 'images/family/' if photo_table == 'family_photos' else 'images/members/'
        remove_private_and_legacy(prefix + photo['filename'])
    db.execute("DELETE FROM photo_comments WHERE photo_type=? AND photo_id IN (SELECT id FROM %s WHERE album_id=?)" % photo_table,
               ('family' if photo_table == 'family_photos' else 'member', album_id))
    db.execute(f"DELETE FROM {photo_table} WHERE album_id=?", (album_id,))
    db.execute(f"DELETE FROM {album_table} WHERE id=?", (album_id,))

@app.route('/members/photos/albums/<int:album_id>/delete', methods=['POST'])
def member_album_delete(album_id):
    if not require_member_access(): return redirect(url_for('login'))
    db = get_db(); album = db.execute("SELECT created_by FROM member_photo_albums WHERE id=?", (album_id,)).fetchone()
    if not album or not (is_admin() or album['created_by'] == get_member_id()):
        db.close(); flash('You can only delete albums you created.', 'error'); return redirect(url_for('member_photo_albums_page'))
    _delete_album_with_photos(db, 'member_photo_albums', 'member_photos', MEMBER_UPLOAD_FOLDER, album_id)
    db.commit(); db.close(); flash('Album and all of its photos were deleted.', 'success')
    return redirect(url_for('member_photo_albums_page'))

@app.route('/members/photos/albums/<int:album_id>/rename', methods=['POST'])
def member_album_rename(album_id):
    if not require_member_access(): return redirect(url_for('login'))
    name = request.form.get('name', '').strip()
    if not name: flash('Album name is required.', 'error'); return redirect(url_for('member_photo_albums_page'))
    db = get_db(); album = db.execute("SELECT created_by FROM member_photo_albums WHERE id=?", (album_id,)).fetchone()
    if not album or not (is_admin() or album['created_by'] == get_member_id()):
        db.close(); flash('You can only rename albums you created.', 'error'); return redirect(url_for('member_photo_albums_page'))
    db.execute("UPDATE member_photo_albums SET name=? WHERE id=?", (name[:150], album_id)); db.commit(); db.close()
    flash('Album renamed.', 'success'); return redirect(url_for('member_photo_albums_page'))

@app.route('/family/photos/albums/<int:album_id>/delete', methods=['POST'])
def family_album_delete(album_id):
    if not require_family_access(): return redirect(url_for('login'))
    if album_id == 1:
        flash('General Photos cannot be deleted.', 'error'); return redirect(url_for('family_photo_albums'))
    db = get_db(); album = db.execute("SELECT created_by FROM photo_albums WHERE id=?", (album_id,)).fetchone()
    if not album or not (is_admin() or album['created_by'] == get_member_id()):
        db.close(); flash('You can only delete albums you created.', 'error'); return redirect(url_for('family_photo_albums'))
    _delete_album_with_photos(db, 'photo_albums', 'family_photos', UPLOAD_FOLDER, album_id)
    db.commit(); db.close(); flash('Album and all of its photos were deleted.', 'success')
    return redirect(url_for('family_photo_albums'))

@app.route('/family/photos/albums/<int:album_id>/rename', methods=['POST'])
def family_album_rename(album_id):
    if not require_family_access(): return redirect(url_for('login'))
    name = request.form.get('name', '').strip()
    if not name: flash('Album name is required.', 'error'); return redirect(url_for('family_photo_albums'))
    db = get_db(); album = db.execute("SELECT created_by FROM photo_albums WHERE id=?", (album_id,)).fetchone()
    if not album or not (is_admin() or album['created_by'] == get_member_id()):
        db.close(); flash('You can only rename albums you created.', 'error'); return redirect(url_for('family_photo_albums'))
    db.execute("UPDATE photo_albums SET name=? WHERE id=?", (name[:150], album_id)); db.commit(); db.close()
    flash('Album renamed.', 'success'); return redirect(url_for('family_photo_albums'))

# Admin Member Photo Routes

@app.route('/admin/member-photos/queue')
@require_role('admin', 'super_admin')
def admin_member_photo_queue():
    """Show member photo moderation queue - pending photos only"""
    db = get_db()
    
    pending_photos = db.execute("""
        SELECT mp.id, mp.filename, mp.caption, mp.created_at,
               m.name as uploader_name, mpa.name as album_name
        FROM member_photos mp
        LEFT JOIN members m ON mp.uploader_id = m.id
        LEFT JOIN member_photo_albums mpa ON mp.album_id = mpa.id
        WHERE mp.status = 'pending'
        ORDER BY mp.created_at ASC
    """).fetchall()
    
    db.close()
    
    return render_template('admin_member_photo_queue.html',
        photos=[dict(p) for p in pending_photos],
        username=session.get('username', ''))

@app.route('/admin/member-photos/approve', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_approve_member_photo():
    """Approve a member photo or all pending photos"""
    db = get_db()
    
    approve_all = request.form.get('approve_all')
    photo_id = request.form.get('photo_id')
    
    if approve_all:
        db.execute("UPDATE member_photos SET status = 'approved' WHERE status = 'pending'")
        flash('All pending member photos approved!', 'success')
    elif photo_id:
        try:
            photo_id = int(photo_id)
            db.execute("UPDATE member_photos SET status = 'approved' WHERE id = ?", (photo_id,))
            flash('Member photo approved!', 'success')
        except (ValueError, TypeError):
            flash('Invalid photo ID.', 'error')
    else:
        flash('No photo selected.', 'error')
    
    db.commit()
    db.close()
    
    return redirect(url_for('admin_member_photo_queue'))

@app.route('/admin/member-photos/reject', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_reject_member_photo():
    """Reject a member photo"""
    photo_id = request.form.get('photo_id', '').strip()
    
    if not photo_id:
        flash('No photo selected.', 'error')
        return redirect(url_for('admin_member_photo_queue'))
    
    try:
        photo_id = int(photo_id)
    except (ValueError, TypeError):
        flash('Invalid photo ID.', 'error')
        return redirect(url_for('admin_member_photo_queue'))
    
    db = get_db()
    db.execute("UPDATE member_photos SET status = 'rejected' WHERE id = ?", (photo_id,))
    db.commit()
    db.close()
    
    flash('Member photo rejected.', 'success')
    return redirect(url_for('admin_member_photo_queue'))

@app.route('/admin/member-photos/albums')
@require_role('admin', 'super_admin')
def admin_member_photo_albums():
    """List pending and approved member photo albums"""
    db = get_db()
    
    pending_albums = db.execute("""
        SELECT mpa.id, mpa.name, mpa.description, mpa.created_by,
               m.name as creator_name, COUNT(mp.id) as photo_count
        FROM member_photo_albums mpa
        LEFT JOIN members m ON mpa.created_by = m.id
        LEFT JOIN member_photos mp ON mpa.id = mp.album_id
        WHERE mpa.status = 'pending'
        GROUP BY mpa.id
        ORDER BY mpa.created_at ASC
    """).fetchall()
    
    approved_albums = db.execute("""
        SELECT mpa.id, mpa.name, mpa.description, mpa.created_by,
               m.name as creator_name, COUNT(mp.id) as photo_count
        FROM member_photo_albums mpa
        LEFT JOIN members m ON mpa.created_by = m.id
        LEFT JOIN member_photos mp ON mpa.id = mp.album_id AND mp.status = 'approved'
        WHERE mpa.status = 'approved'
        GROUP BY mpa.id
        ORDER BY mpa.name ASC
    """).fetchall()
    
    db.close()
    
    return render_template('admin_member_photo_albums.html',
        pending_albums=[dict(a) for a in pending_albums],
        approved_albums=[dict(a) for a in approved_albums],
        username=session.get('username', ''))

@app.route('/admin/member-photos/album/approve', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_approve_member_album():
    """Approve a member photo album"""
    album_id = request.form.get('album_id', '').strip()
    
    if not album_id:
        flash('No album selected.', 'error')
        return redirect(url_for('admin_member_photo_albums'))
    
    try:
        album_id = int(album_id)
    except (ValueError, TypeError):
        flash('Invalid album ID.', 'error')
        return redirect(url_for('admin_member_photo_albums'))
    
    db = get_db()
    db.execute("UPDATE member_photo_albums SET status = 'approved' WHERE id = ?", (album_id,))
    db.commit()
    db.close()
    
    flash('Member photo album approved!', 'success')
    return redirect(url_for('admin_member_photo_albums'))

@app.route('/admin/member-photos/album/delete', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_delete_member_album():
    """Delete a member photo album"""
    album_id = request.form.get('album_id', '').strip()
    
    if not album_id:
        flash('No album selected.', 'error')
        return redirect(url_for('admin_member_photo_albums'))
    
    try:
        album_id = int(album_id)
    except (ValueError, TypeError):
        flash('Invalid album ID.', 'error')
        return redirect(url_for('admin_member_photo_albums'))
    
    db = get_db()
    # Delete all photos in the album first
    photos = db.execute("SELECT filename FROM member_photos WHERE album_id = ?", (album_id,)).fetchall()
    for photo in photos:
        remove_private_and_legacy('images/members/' + photo['filename'])
    
    db.execute("DELETE FROM member_photos WHERE album_id = ?", (album_id,))
    db.execute("DELETE FROM member_photo_albums WHERE id = ?", (album_id,))
    db.commit()
    db.close()
    
    flash('Member photo album deleted.', 'success')
    return redirect(url_for('admin_member_photo_albums'))

@app.route('/profile/photo/upload', methods=['POST'])
def upload_profile_photo():
    """Upload profile photo for current member"""
    if 'user_id' not in session:
        flash('Please log in to upload a photo.', 'error')
        return redirect(url_for('login'))
    
    # Check if user is pending (not allowed to upload)
    if session.get('status') == 'pending':
        flash('Pending members cannot upload profile photos.', 'error')
        return redirect(request.referrer or url_for('family_home'))
    
    # Check if file is in request
    if 'photo' not in request.files:
        flash('No file selected.', 'error')
        return redirect(request.referrer or url_for('family_home'))
    
    file = request.files['photo']
    
    if file.filename == '':
        flash('No file selected.', 'error')
        return redirect(request.referrer or url_for('family_home'))
    
    if not allowed_file(file.filename):
        flash('Only JPG, PNG, and GIF files are allowed.', 'error')
        return redirect(request.referrer or url_for('family_home'))
    
    try:
        filename = _validated_photo(file)
    except ValueError as exc:
        flash(str(exc), 'error')
        return redirect(request.referrer or url_for('family_home'))
    os.makedirs(PROFILE_PHOTO_FOLDER, exist_ok=True)
    saved = False
    committed = False
    db = get_db()
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            member = db.execute('SELECT profile_photo FROM members WHERE id=?', (get_member_id(),)).fetchone()
            if not member:
                raise ValueError('Member not found')
            old_filename = member['profile_photo']
            old_is_shared = old_filename and db.execute('SELECT 1 FROM members WHERE profile_photo=? AND id<>? LIMIT 1', (old_filename, get_member_id())).fetchone()
            saved = True
            file.save(os.path.join(PROFILE_PHOTO_FOLDER, filename))
            db.execute('UPDATE members SET profile_photo=? WHERE id=?', (filename, get_member_id()))
        committed = True
        if not old_is_shared:
            _remove_owned_photo(PROFILE_PHOTO_FOLDER, old_filename)
        flash('Profile photo updated successfully!', 'success')
    except Exception:
        if saved and not committed:
            _remove_owned_photo(PROFILE_PHOTO_FOLDER, filename)
        flash('An error occurred while uploading the photo. Please try again.', 'error')
    finally:
        db.close()
    return redirect(request.referrer or url_for('family_home'))

def format_member_chat_message(row):
    """Shape a member chat row for browser polling."""
    msg = dict(row)
    msg['member_name'] = msg.get('member_name') or 'Unknown'
    msg['friendly_time'] = friendly_time_filter(msg.get('created_at'))
    msg['is_mine'] = msg.get('member_id') == get_member_id()
    return msg

def get_member_chat_message(db, message_id):
    row = db.execute("""
        SELECT cm.*, m.name as member_name
        FROM chat_messages cm
        LEFT JOIN members m ON cm.member_id = m.id
        WHERE cm.id = ?
    """, (message_id,)).fetchone()
    return format_member_chat_message(row) if row else None

def format_family_chat_message(db, row):
    """Shape a family chat row and include the firefighter relation label."""
    msg = dict(row)
    if msg.get('role') == 'family' and msg.get('linked_member_id'):
        linked_member = db.execute(
            "SELECT name FROM members WHERE id=?",
            (msg['linked_member_id'],)
        ).fetchone()
        if linked_member:
            msg['display_name'] = f"{msg.get('member_name') or 'Family member'} (family of {linked_member['name']})"
        else:
            msg['display_name'] = msg.get('member_name') or 'Family member'
    else:
        msg['display_name'] = msg.get('member_name') or 'Local 3494'
    msg['friendly_time'] = friendly_time_filter(msg.get('created_at'))
    msg['is_mine'] = msg.get('member_id') == get_member_id()
    return msg

def get_family_chat_message(db, message_id):
    row = db.execute("""
        SELECT fc.id, fc.member_id, fc.message, fc.created_at, m.name as member_name, m.role, m.linked_member_id
        FROM family_chat fc
        LEFT JOIN members m ON fc.member_id = m.id
        WHERE fc.id = ?
    """, (message_id,)).fetchone()
    return format_family_chat_message(db, row) if row else None

def format_discussion_comment(row):
    """Shape a discussion comment for live reply updates."""
    comment = dict(row)
    comment['author_name'] = comment.get('author_name') or 'Anonymous'
    comment['friendly_time'] = friendly_time_filter(comment.get('created_at'))
    comment['is_mine'] = comment.get('author_id') == get_member_id()
    comment['profile_photo_url'] = get_profile_photo(comment.get('author_id')) if comment.get('author_id') else ''
    comment['like_count'] = comment.get('like_count', 0)
    comment['heart_count'] = comment.get('heart_count', 0)
    comment['user_liked'] = bool(comment.get('user_liked'))
    comment['user_hearted'] = bool(comment.get('user_hearted'))
    return comment

def get_family_discussion_comment(db, comment_id):
    row = db.execute("""
        SELECT dc.*, m.name as author_name, m.profile_photo, m.id as author_id,
               (SELECT COUNT(*) FROM discussion_reactions WHERE comment_id = dc.id AND reaction_type = 'like') as like_count,
               (SELECT COUNT(*) FROM discussion_reactions WHERE comment_id = dc.id AND reaction_type = 'heart') as heart_count,
               (SELECT COUNT(*) FROM discussion_reactions WHERE comment_id = dc.id AND member_id = ? AND reaction_type = 'like') as user_liked,
               (SELECT COUNT(*) FROM discussion_reactions WHERE comment_id = dc.id AND member_id = ? AND reaction_type = 'heart') as user_hearted
        FROM discussion_comments dc
        LEFT JOIN members m ON dc.author_id = m.id
        WHERE dc.id = ? AND dc.hidden = 0
    """, (get_member_id(), get_member_id(), comment_id)).fetchone()
    return format_discussion_comment(row) if row else None

def get_member_discussion_comment(db, comment_id):
    row = db.execute("""
        SELECT dc.*, m.name as author_name, m.profile_photo as author_photo, m.id as author_id
        FROM discussion_comments dc
        LEFT JOIN members m ON dc.author_id = m.id
        WHERE dc.id = ? AND dc.hidden = 0
    """, (comment_id,)).fetchone()
    return format_discussion_comment(row) if row else None

def format_event_message(row):
    """Shape an event message for live event-discussion updates."""
    message = dict(row)
    message['name'] = message.get('name') or 'Unknown'
    message['friendly_time'] = friendly_time_filter(message.get('created_at'))
    message['short_time'] = str(message.get('created_at') or '')[11:16]
    message['is_mine'] = message.get('member_id') == get_member_id()
    return message

def event_message_schema(db):
    """Return the event-message user/content columns used by this database."""
    columns = {row['name'] for row in db.execute("PRAGMA table_info(event_messages)").fetchall()}
    if {'author_id', 'content'} <= columns:
        return 'author_id', 'content'
    if {'member_id', 'message'} <= columns:
        return 'member_id', 'message'
    raise RuntimeError('event_messages table has no supported schema')

def get_event_message(db, message_id):
    author_column, content_column = event_message_schema(db)
    row = db.execute("""
        SELECT em.id, em.event_id, em.{author_column} AS member_id,
               em.{content_column} AS message, em.created_at, m.name
        FROM event_messages em
        JOIN members m ON em.{author_column} = m.id
        WHERE em.id = ?
    """.format(author_column=author_column, content_column=content_column), (message_id,)).fetchone()
    return format_event_message(row) if row else None

@app.route('/family/chat')
def family_chat():
    """Show family chat"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    db = get_db()
    
    # Fetch the newest 50 messages, then display them oldest-to-newest.
    messages = db.execute("""
        SELECT * FROM (
            SELECT fc.id, fc.member_id, fc.message, fc.created_at, m.name as member_name, m.role, m.linked_member_id
            FROM family_chat fc
            LEFT JOIN members m ON fc.member_id = m.id
            ORDER BY fc.id DESC
            LIMIT 50
        )
        ORDER BY id ASC
    """).fetchall()
    
    messages_list = [format_family_chat_message(db, msg) for msg in messages]
    
    db.close()
    
    return render_template('family_chat.html',
        messages=messages_list,
        username=session.get('username', ''),
        role=session.get('role', 'member'))

@app.route('/family/chat/send', methods=['POST'])
def family_chat_send():
    """Send a message to family chat"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    message = request.form.get('message', '').strip()
    
    if not message:
        flash('Please enter a message.', 'error')
        return redirect(url_for('family_chat'))
    
    db = get_db()
    cursor = db.execute("""
        INSERT INTO family_chat (member_id, message)
        VALUES (?, ?)
    """, (get_member_id(), message))
    message_id = cursor.lastrowid
    db.commit()
    notify_mentions(message, get_member_id(), 'Family Chat')
    sent_message = get_family_chat_message(db, message_id)
    db.close()
    
    message_snippet = message[:100]
    send_push_notification('family_chat', 'New Family Chat', message_snippet, exclude_user_id=get_member_id())

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(success=True, message=sent_message)
    
    return redirect(url_for('family_chat'))

@app.route('/family/chat/messages')
def family_chat_messages():
    """Return recent family chat messages for live updates."""
    if not require_family_access():
        return jsonify(success=False, error='Login required'), 401

    after_id = request.args.get('after_id', '0')
    try:
        after_id = int(after_id)
    except ValueError:
        after_id = 0

    db = get_db()
    if after_id > 0:
        rows = db.execute("""
            SELECT fc.id, fc.member_id, fc.message, fc.created_at, m.name as member_name, m.role, m.linked_member_id
            FROM family_chat fc
            LEFT JOIN members m ON fc.member_id = m.id
            WHERE fc.id > ?
            ORDER BY fc.id ASC
            LIMIT 100
        """, (after_id,)).fetchall()
    else:
        rows = db.execute("""
            SELECT * FROM (
                SELECT fc.id, fc.member_id, fc.message, fc.created_at, m.name as member_name, m.role, m.linked_member_id
                FROM family_chat fc
                LEFT JOIN members m ON fc.member_id = m.id
                ORDER BY fc.id DESC
                LIMIT 50
            )
            ORDER BY id ASC
        """).fetchall()

    messages = [format_family_chat_message(db, row) for row in rows]
    db.close()
    return jsonify(success=True, messages=messages)


@app.route('/admin')
def admin():
    if 'user_id' not in session or not is_admin():
        flash('Admin access required.', 'error')
        return redirect(url_for('members'))
    
    db = get_db()
    
    # Get all members for members management tab (include linked member name for family accounts)
    all_members = db.execute("""
        SELECT m.id, m.name, m.email, m.role, m.status, m.created_at, m.linked_member_id,
               p.name as linked_member_name
        FROM members m
        LEFT JOIN members p ON m.linked_member_id = p.id
        ORDER BY m.name ASC
    """).fetchall()
    members_list = [dict(m) for m in all_members]
    
    # Get pending members
    pending_members = [m for m in members_list if m['status'] == 'pending']
    
    # Get all store orders
    all_orders = db.execute("""
        SELECT id, item_name, size, quantity, price, customer_name, customer_email, payment_method, order_status, created_at FROM store_orders ORDER BY created_at DESC
    """).fetchall()
    orders_list = [dict(o) for o in all_orders]
    
    # Calculate total revenue (sum of fulfilled orders)
    total_revenue = db.execute("""
        SELECT SUM(price) FROM store_orders WHERE order_status = 'fulfilled'
    """).fetchone()[0] or 0
    
    # Get all events with signups
    all_events = db.execute("""
        SELECT id, title, event_date, event_time, location, description, event_type, signup_enabled, visibility FROM events ORDER BY event_date DESC
    """).fetchall()
    events_list = [dict(e) for e in all_events]
    
    # Fetch signups for each event
    for event in events_list:
        signups = db.execute(
            "SELECT m.name, es.note FROM event_signups es JOIN members m ON es.member_id=m.id WHERE es.event_id=?",
            (event['id'],)
        ).fetchall()
        event['signups'] = [dict(s) for s in signups]
    
    # Get all bulletin posts
    all_posts = db.execute("""
        SELECT bp.id, bp.title, bp.content, bp.pinned, bp.created_at, m.name as author_name
        FROM bulletin_posts bp
        LEFT JOIN members m ON bp.author_id = m.id
        ORDER BY bp.pinned DESC, bp.created_at DESC
    """).fetchall()
    posts_list = [dict(p) for p in all_posts]
    
    # Get count of pending photos for badge
    pending_photos_count = db.execute("""
        SELECT COUNT(*) FROM family_photos WHERE status = 'pending'
    """).fetchone()[0]
    
    # Get contact messages
    contact_messages = db.execute("SELECT * FROM contact_messages ORDER BY created_at DESC").fetchall()
    
    db.close()
    
    return render_template('admin.html',
        members=members_list,
        pending_members=pending_members,
        is_super_admin=is_super_admin(),
        orders=orders_list,
        total_revenue=total_revenue,
        events=events_list,
        posts=posts_list,
        pending_photos=pending_photos_count,
        contact_messages=[dict(m) for m in contact_messages],
        username=get_member_name())

# ========== ADMIN MESSAGE ROUTES ==========

@app.route('/admin/messages/mark-viewed', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_messages_mark_viewed():
    db = get_db()
    db.execute("UPDATE contact_messages SET viewed_at = datetime('now') WHERE viewed_at IS NULL")
    db.commit()
    db.close()
    return '', 204

@app.route('/admin/messages/<int:msg_id>/status', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_message_status(msg_id):
    new_status = request.form.get('status')
    if new_status not in ('new', 'in_progress', 'closed'):
        return '', 400
    db = get_db()
    db.execute("UPDATE contact_messages SET status = ? WHERE id = ?", (new_status, msg_id))
    db.commit()
    db.close()
    return redirect('/admin?tab=messages')

# ========== ADMIN ROUTES ==========
@app.route('/admin/members/role', methods=['POST'])
@require_role('super_admin')
def admin_update_member_role():
    """Update a member's role (super_admin only)"""
    member_id = request.form.get('member_id', '').strip()
    new_role = request.form.get('role', '').strip()
    
    if not member_id or new_role not in ['member', 'board_member', 'admin', 'super_admin', 'family']:
        flash('Invalid member or role.', 'error')
        return redirect('/admin?tab=members')
    
    db = get_db()
    
    # Prevent super_admin from demoting themselves
    current_user_id = get_member_id()
    if int(member_id) == current_user_id and new_role != 'super_admin':
        flash('You cannot demote yourself from super_admin.', 'error')
        db.close()
        return redirect('/admin?tab=members')
    
    # Update role
    db.execute("UPDATE members SET role = ? WHERE id = ?", (new_role, member_id))
    db.commit()
    db.close()
    
    flash('Member role updated successfully.', 'success')
    return redirect('/admin?tab=members')

@app.route('/admin/members/approve', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_approve_member():
    """Approve a pending member (admin+ only)"""
    member_id = request.form.get('member_id', '').strip()
    action = request.form.get('action', '').strip()  # 'approve' or 'suspend'
    
    if not member_id or action not in ['approve', 'suspend']:
        flash('Invalid request.', 'error')
        return redirect('/admin?tab=pending')
    
    db = get_db()
    new_status = 'active' if action == 'approve' else 'suspended'
    
    # Get member details before updating
    member = db.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
    
    db.execute("UPDATE members SET status = ? WHERE id = ?", (new_status, member_id))
    db.commit()
    
    # Send notification emails if approved
    if action == 'approve' and member:
        # Email to approved member
        member_html = f"""
        <html>
        <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
            <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
                <h2 style="color: #B91C1C;">Your Account Has Been Approved!</h2>
                <p>Hello {member['name']},</p>
                <p>Your Local 3494 account has been approved and is now active. You can now log in to the portal and access all member resources.</p>
                <p style="margin-top: 20px;">
                    <a href="{BASE_URL}/login" style="display: inline-block; background-color: #B91C1C; color: white; padding: 12px 30px; text-decoration: none; border-radius: 4px; font-weight: bold;">
                        Log In Now
                    </a>
                </p>
                <p>Welcome to Local 3494!</p>
                <p>—<br>Local 3494 Admin</p>
            </div>
        </body>
        </html>
        """
        
        send_email(
            member['email'],
            'Your Local 3494 account has been approved!',
            member_html
        )
        
        # If this is a family member, also email the linked firefighter
        if member['role'] == 'family' and member['linked_member_id']:
            firefighter = db.execute(
                "SELECT name, email FROM members WHERE id = ?",
                (member['linked_member_id'],)
            ).fetchone()
            
            if firefighter:
                firefighter_html = f"""
                <html>
                <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
                    <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
                        <h2 style="color: #B91C1C;">Family Member Account Approved</h2>
                        <p>Hello {firefighter['name']},</p>
                        <p>Your family member <strong>{member['name']}</strong>'s account has been approved and is now active. They can now access the Local 3494 Family Portal.</p>
                        <p>—<br>Local 3494 Admin</p>
                    </div>
                </body>
                </html>
                """
                
                send_email(
                    firefighter['email'],
                    f'Your family member {member["name"]} account has been approved',
                    firefighter_html
                )
    
    db.close()
    
    action_text = 'approved' if action == 'approve' else 'suspended'
    flash(f'Member {action_text} successfully.', 'success')
    return redirect('/admin?tab=pending')

@app.route('/admin/members/delete', methods=['POST'])
@require_role('super_admin')
def admin_delete_member():
    """Permanently delete a member account (super_admin only)"""
    member_id = request.form.get('member_id', '').strip()
    
    if not member_id:
        flash('Invalid request.', 'error')
        return redirect('/admin?tab=members')
    
    db = get_db()
    
    # Don't allow deleting yourself
    if str(member_id) == str(session.get('user_id')):
        flash('You cannot delete your own account.', 'error')
        db.close()
        return redirect('/admin?tab=members')
    
    member = db.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
    if not member:
        flash('Member not found.', 'error')
        db.close()
        return redirect('/admin?tab=members')
    
    member_name = member['name']
    
    files_to_remove = []
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            def columns(table):
                return {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}
            def delete_if_present(table, column):
                if column in columns(table):
                    db.execute(f'DELETE FROM {table} WHERE {column}=?', (member_id,))
            def clear_if_present(table, column):
                if column in columns(table):
                    db.execute(f'UPDATE {table} SET {column}=NULL WHERE {column}=?', (member_id,))

            # Capture all files whose owning rows are removed, including comments on owned posts.
            attachments = db.execute("""SELECT image_filename FROM discussion_comments
                WHERE image_filename IS NOT NULL AND (author_id=? OR post_id IN
                (SELECT id FROM discussion_posts WHERE author_id=?))""", (member_id, member_id)).fetchall()
            for row in attachments:
                files_to_remove.append(('discussion_comments', 'image_filename', 'images/discussion_attachments', DISCUSSION_ATTACHMENTS_FOLDER, row[0]))
            for table, photo_type, folder, relative in (
                ('family_photos', 'family', UPLOAD_FOLDER, 'images/family'),
                ('member_photos', 'member', MEMBER_UPLOAD_FOLDER, 'images/members')):
                for photo in db.execute(f'SELECT id, filename FROM {table} WHERE uploader_id=?', (member_id,)).fetchall():
                    db.execute('DELETE FROM photo_comments WHERE photo_type=? AND photo_id=?', (photo_type, photo['id']))
                    files_to_remove.append((table, 'filename', relative, folder, photo['filename']))
            if member['profile_photo']:
                files_to_remove.append(('members', 'profile_photo', 'images/profiles', PROFILE_PHOTO_FOLDER, member['profile_photo']))

            db.execute("DELETE FROM discussion_reactions WHERE member_id=? OR post_id IN (SELECT id FROM discussion_posts WHERE author_id=?) OR comment_id IN (SELECT id FROM discussion_comments WHERE author_id=? OR post_id IN (SELECT id FROM discussion_posts WHERE author_id=?))", (member_id, member_id, member_id, member_id))
            db.execute("DELETE FROM discussion_comments WHERE author_id=? OR post_id IN (SELECT id FROM discussion_posts WHERE author_id=?)", (member_id, member_id))
            db.execute('DELETE FROM discussion_posts WHERE author_id=?', (member_id,))
            for table, column in (('family_invitations','firefighter_id'), ('event_signups','member_id'),
                                  ('event_declines','member_id'), ('family_event_rsvps','user_id'),
                                  ('chat_messages','member_id'), ('family_chat','member_id'),
                                  ('push_tokens','user_id'), ('notification_preferences','user_id'),
                                  ('notifications','user_id'), ('password_reset_tokens','member_id'),
                                  ('family_photos','uploader_id'), ('member_photos','uploader_id'),
                                  ('photo_comments','commenter_id')):
                delete_if_present(table, column)
            if columns('event_messages'):
                author_column, _ = event_message_schema(db)
                delete_if_present('event_messages', author_column)
            for table, column in (('members','linked_member_id'), ('events','created_by'),
                                  ('photo_albums','created_by'), ('member_photo_albums','created_by'),
                                  ('member_documents','added_by')):
                clear_if_present(table, column)
            community_cols = columns('family_community_events')
            if 'created_by_id' in community_cols:
                creator_info = next(row for row in db.execute('PRAGMA table_info(family_community_events)') if row['name'] == 'created_by_id')
                # Some deployed schemas declared this polymorphic ID NOT NULL.
                anonymous_id = 0 if creator_info['notnull'] else None
                db.execute("UPDATE family_community_events SET created_by_id=?, created_by_name='Deleted member' WHERE created_by_id=?", (anonymous_id, member_id))
            if 'created_by' in community_cols:
                clear_if_present('family_community_events', 'created_by')
            db.execute('DELETE FROM members WHERE id=?', (member_id,))

        # Remove only files no longer referenced, and only after the transaction commits.
        for table, column, relative, folder, filename in files_to_remove:
            if filename and not db.execute(f'SELECT 1 FROM {table} WHERE {column}=? LIMIT 1', (filename,)).fetchone():
                _remove_owned_photo(folder, filename)
                _remove_owned_photo(os.path.join(app.root_path, 'static', relative), filename)
    finally:
        db.close()

    flash(f'Member "{member_name}" has been permanently deleted.', 'success')
    return redirect('/admin?tab=members')

@app.route('/admin/store/orders', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_update_order():
    """Update store order status (admin+ only)"""
    order_id = request.form.get('order_id', '').strip()
    new_status = request.form.get('status', '').strip()
    
    if not order_id or new_status not in ['pending', 'paid', 'fulfilled']:
        flash('Invalid order or status.', 'error')
        return redirect('/admin?tab=orders')
    
    db = get_db()
    db.execute("UPDATE store_orders SET order_status = ? WHERE id = ?", (new_status, order_id))
    db.commit()
    db.close()
    
    flash('Order status updated successfully.', 'success')
    return redirect('/admin?tab=orders')

@app.route('/admin/events/edit', methods=['POST'])
@require_role('board_member', 'admin', 'super_admin')
def admin_edit_event():
    """Edit an event (board+ only)"""
    event_id = request.form.get('event_id', '').strip()
    title = request.form.get('title', '').strip()
    description = request.form.get('description', '').strip()
    location = request.form.get('location', '').strip()
    event_date = request.form.get('event_date', '').strip()
    event_time = request.form.get('event_time', '').strip()
    signup_enabled = 1 if request.form.get('signup_enabled') else 0
    
    # Build visibility string from checkboxes
    visibility_targets = []
    if request.form.get('visibility_public_homepage'):
        visibility_targets.append('public_homepage')
    if request.form.get('visibility_member_portal'):
        visibility_targets.append('member_portal')
    if request.form.get('visibility_family_section'):
        visibility_targets.append('family_section')
    visibility = ','.join(visibility_targets) if visibility_targets else 'member_portal'
    event_type = 'public' if 'public_homepage' in visibility_targets else 'member'
    
    if not all([event_id, title, event_date, location]):
        flash('Please fill in all required fields.', 'error')
        return redirect('/admin?tab=events')
    
    if not _valid_event_datetime(event_date, event_time):
        flash('Enter a valid date and time.', 'error')
        return redirect('/admin?tab=events')

    db = get_db()
    db.execute("""
        UPDATE events 
        SET title = ?, description = ?, location = ?, event_date = ?, event_time = ?, event_type = ?, signup_enabled = ?, visibility = ?
        WHERE id = ?
    """, (title, description, location, event_date, event_time, event_type, signup_enabled, visibility, event_id))
    db.commit()
    db.close()
    
    flash('Event updated successfully.', 'success')
    return redirect('/admin?tab=events')

@app.route('/admin/events/delete', methods=['POST'])
@require_role('board_member', 'admin', 'super_admin')
def admin_delete_event():
    """Delete an event (board+ only)"""
    event_id = request.form.get('event_id', '').strip()
    
    if not event_id:
        flash('Invalid event.', 'error')
        return redirect('/admin?tab=events')
    
    db = get_db()
    db.execute("DELETE FROM event_signups WHERE event_id = ?", (event_id,))
    db.execute("DELETE FROM events WHERE id = ?", (event_id,))
    db.commit()
    db.close()
    
    flash('Event deleted successfully.', 'success')
    return redirect('/admin?tab=events')

@app.route('/admin/events/create', methods=['POST'])
@require_role('board_member', 'admin', 'super_admin')
def admin_create_event():
    """Create a new event from admin panel"""
    title = request.form.get('title', '').strip()
    description = request.form.get('description', '').strip()
    location = request.form.get('location', '').strip()
    event_date = request.form.get('event_date', '').strip()
    event_time = request.form.get('event_time', '').strip()
    signup_enabled = 1 if request.form.get('signup_enabled') else 0
    
    visibility_targets = []
    if request.form.get('visibility_public_homepage'):
        visibility_targets.append('public_homepage')
    if request.form.get('visibility_member_portal'):
        visibility_targets.append('member_portal')
    if request.form.get('visibility_family_section'):
        visibility_targets.append('family_section')
    visibility = ','.join(visibility_targets) if visibility_targets else 'member_portal'
    event_type = 'public' if 'public_homepage' in visibility_targets else 'member'
    
    if not all([title, event_date, location]):
        flash('Please fill in all required fields.', 'error')
        return redirect('/admin?tab=events')
    
    if not _valid_event_datetime(event_date, event_time):
        flash('Enter a valid date and time.', 'error')
        return redirect('/admin?tab=events')

    db = get_db()
    db.execute("""
        INSERT INTO events (title, description, location, event_date, event_time, event_type, signup_enabled, visibility, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (title, description, location, event_date, event_time, event_type, signup_enabled, visibility, session.get('user_id')))
    db.commit()
    db.close()
    
    send_push_notification('events', 'New Event Posted', title)
    flash('Event created successfully!', 'success')
    return redirect('/admin?tab=events')

@app.route('/admin/bulletin/delete', methods=['POST'])
@require_role('board_member', 'admin', 'super_admin')
def admin_delete_bulletin():
    """Delete a bulletin post (board+ only)"""
    post_id = request.form.get('post_id', '').strip()
    
    if not post_id:
        flash('Invalid post.', 'error')
        return redirect('/admin?tab=bulletin')
    
    db = get_db()
    db.execute("DELETE FROM bulletin_posts WHERE id = ?", (post_id,))
    db.commit()
    db.close()
    
    flash('Post deleted successfully.', 'success')
    return redirect('/admin?tab=bulletin')

@app.route('/admin/bulletin/pin', methods=['POST'])
@require_role('board_member', 'admin', 'super_admin')
def admin_pin_bulletin():
    """Pin or unpin a bulletin post (board+ only)"""
    post_id = request.form.get('post_id', '').strip()
    
    if not post_id:
        flash('Invalid post.', 'error')
        return redirect('/admin?tab=bulletin')
    
    db = get_db()
    post = db.execute("SELECT pinned FROM bulletin_posts WHERE id = ?", (post_id,)).fetchone()
    
    if post:
        new_pinned = 0 if post['pinned'] else 1
        db.execute("UPDATE bulletin_posts SET pinned = ? WHERE id = ?", (new_pinned, post_id))
        db.commit()
        flash('Post pin status updated.', 'success')
    else:
        flash('Post not found.', 'error')
    
    db.close()
    return redirect('/admin?tab=bulletin')

# ========== Photo Moderation Routes ==========

@app.route('/admin/photos/queue')
@require_role('admin', 'super_admin')
def admin_photo_queue():
    """Show photo moderation queue - pending photos only"""
    db = get_db()
    
    pending_photos = db.execute("""
        SELECT fp.id, fp.filename, fp.caption, fp.created_at,
               m.name as uploader_name, pa.name as album_name
        FROM family_photos fp
        LEFT JOIN members m ON fp.uploader_id = m.id
        LEFT JOIN photo_albums pa ON fp.album_id = pa.id
        WHERE fp.status = 'pending'
        ORDER BY fp.created_at ASC
    """).fetchall()
    
    db.close()
    
    return render_template('admin_photo_queue.html',
        photos=[dict(p) for p in pending_photos],
        username=session.get('username', ''))

@app.route('/admin/photos/approve', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_approve_photo():
    """Approve a photo or all pending photos"""
    db = get_db()
    
    approve_all = request.form.get('approve_all')
    photo_id = request.form.get('photo_id')
    
    if approve_all:
        db.execute("UPDATE family_photos SET status = 'approved' WHERE status = 'pending'")
        flash('All pending photos approved!', 'success')
    elif photo_id:
        try:
            photo_id = int(photo_id)
            db.execute("UPDATE family_photos SET status = 'approved' WHERE id = ?", (photo_id,))
            flash('Photo approved!', 'success')
        except (ValueError, TypeError):
            flash('Invalid photo ID.', 'error')
    else:
        flash('No photo selected.', 'error')
    
    db.commit()
    db.close()
    
    return redirect(url_for('admin_photo_queue'))

@app.route('/admin/photos/reject', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_reject_photo():
    """Reject a photo"""
    photo_id = request.form.get('photo_id', '').strip()
    
    if not photo_id:
        flash('No photo selected.', 'error')
        return redirect(url_for('admin_photo_queue'))
    
    try:
        photo_id = int(photo_id)
    except (ValueError, TypeError):
        flash('Invalid photo ID.', 'error')
        return redirect(url_for('admin_photo_queue'))
    
    db = get_db()
    db.execute("UPDATE family_photos SET status = 'rejected' WHERE id = ?", (photo_id,))
    db.commit()
    db.close()
    
    flash('Photo rejected.', 'success')
    return redirect(url_for('admin_photo_queue'))

@app.route('/admin/photos/albums')
@require_role('admin', 'super_admin')
def admin_photo_albums():
    """Manage photo albums - approve, rename, delete"""
    db = get_db()
    
    albums = db.execute("""
        SELECT pa.id, pa.name, pa.status, pa.created_by,
               m.name as created_by_name,
               COUNT(fp.id) as photo_count
        FROM photo_albums pa
        LEFT JOIN members m ON pa.created_by = m.id
        LEFT JOIN family_photos fp ON pa.id = fp.album_id
        GROUP BY pa.id
        ORDER BY pa.status DESC, pa.name ASC
    """).fetchall()
    
    db.close()
    
    return render_template('admin_photo_albums.html',
        albums=[dict(a) for a in albums],
        username=session.get('username', ''))

@app.route('/admin/photos/album/approve', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_approve_album():
    """Approve a pending album request"""
    album_id = request.form.get('album_id', '').strip()
    
    if not album_id:
        flash('No album selected.', 'error')
        return redirect(url_for('admin_photo_albums'))
    
    try:
        album_id = int(album_id)
    except (ValueError, TypeError):
        flash('Invalid album ID.', 'error')
        return redirect(url_for('admin_photo_albums'))
    
    db = get_db()
    db.execute("UPDATE photo_albums SET status = 'approved' WHERE id = ?", (album_id,))
    db.commit()
    db.close()
    
    flash('Album approved!', 'success')
    return redirect(url_for('admin_photo_albums'))

@app.route('/admin/photos/album/rename', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_rename_album():
    """Rename a photo album"""
    album_id = request.form.get('album_id', '').strip()
    new_name = request.form.get('new_name', '').strip()
    
    if not album_id or not new_name:
        flash('Album ID and new name are required.', 'error')
        return redirect(url_for('admin_photo_albums'))
    
    try:
        album_id = int(album_id)
    except (ValueError, TypeError):
        flash('Invalid album ID.', 'error')
        return redirect(url_for('admin_photo_albums'))
    
    db = get_db()
    db.execute("UPDATE photo_albums SET name = ? WHERE id = ?", (new_name, album_id))
    db.commit()
    db.close()
    
    flash('Album renamed successfully!', 'success')
    return redirect(url_for('admin_photo_albums'))

@app.route('/admin/photos/album/delete', methods=['POST'])
@require_role('admin', 'super_admin')
def admin_delete_album():
    """Delete a photo album and every photo stored in it."""
    album_id = request.form.get('album_id', '').strip()
    
    if not album_id:
        flash('No album selected.', 'error')
        return redirect(url_for('admin_photo_albums'))
    
    try:
        album_id = int(album_id)
    except (ValueError, TypeError):
        flash('Invalid album ID.', 'error')
        return redirect(url_for('admin_photo_albums'))
    
    # Don't allow deleting the General Photos album (id=1)
    if album_id == 1:
        flash('Cannot delete the General Photos album.', 'error')
        return redirect(url_for('admin_photo_albums'))
    
    db = get_db()
    
    _delete_album_with_photos(db, 'photo_albums', 'family_photos', UPLOAD_FOLDER, album_id)
    db.commit()
    db.close()
    
    flash('Album and all of its photos were deleted.', 'success')
    return redirect(url_for('admin_photo_albums'))

# ========== PART A: Member Store ==========
@app.route('/members/store')
def members_store():
    """Member-only store page"""
    if not require_member_access():
        return redirect(url_for('login'))
    if session.get('role') == 'family':
        return redirect(url_for('family_home'))
    
    db = get_db()
    # Show all active items (both public and member type)
    items = db.execute(
        "SELECT * FROM store_items WHERE active=1 ORDER BY id ASC"
    ).fetchall()
    db.close()
    
    items_list = [dict(item) for item in items]
    
    # Parse JSON sizes for template
    for item in items_list:
        if item['sizes']:
            try:
                item['sizes_list'] = json.loads(item['sizes'])
            except:
                item['sizes_list'] = []
        else:
            item['sizes_list'] = []
    
    return render_template('member_store.html', items=items_list, username=get_member_name())

@app.route('/members/store/order', methods=['POST'])
def members_store_order():
    if not require_member_access():
        return redirect(url_for('login'))
    if session.get('role') == 'family':
        return redirect(url_for('family_home'))
    return _submit_store_order('member', 'members_store')

# ========== PART B: Events & Signup ==========
@app.route('/members/events')
def members_events():
    """Show all events with signup functionality (filtered by visibility)"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    db = get_db()
    member_id = get_member_id()
    today = date.today().isoformat()
    
    # Fetch upcoming events (event_date >= today)
    upcoming_events = db.execute("""
        SELECT * FROM events 
        WHERE (visibility LIKE '%member_portal%' OR visibility LIKE '%public_homepage%')
        AND event_date >= ?
        ORDER BY event_date ASC
    """, (today,)).fetchall()
    
    # Fetch past events (event_date < today)
    past_events = db.execute("""
        SELECT * FROM events 
        WHERE (visibility LIKE '%member_portal%' OR visibility LIKE '%public_homepage%')
        AND event_date < ?
        ORDER BY event_date DESC
    """, (today,)).fetchall()
    
    # Helper function to enrich event with signup info
    def enrich_event(event, include_user_status=True):
        event_dict = dict(event)
        
        # Parse supplies JSON
        if event_dict['supplies']:
            try:
                event_dict['supplies_list'] = json.loads(event_dict['supplies'])
            except:
                event_dict['supplies_list'] = []
        else:
            event_dict['supplies_list'] = []
        
        # Check if current member is signed up (only for upcoming)
        if include_user_status:
            signup = db.execute(
                "SELECT * FROM event_signups WHERE event_id=? AND member_id=?",
                (event_dict['id'], member_id)
            ).fetchone()
            event_dict['user_signed_up'] = signup is not None
        
        # Get list of members who signed up
        signups = db.execute(
            "SELECT m.name FROM event_signups es JOIN members m ON es.member_id=m.id WHERE es.event_id=?",
            (event_dict['id'],)
        ).fetchall()
        event_dict['signups_list'] = [dict(s)['name'] for s in signups]
        
        # Check if current member declined
        if include_user_status:
            decline = db.execute(
                "SELECT id FROM event_declines WHERE event_id=? AND member_id=?",
                (event_dict['id'], member_id)
            ).fetchone()
            event_dict['user_declined'] = decline is not None
        else:
            event_dict['user_declined'] = False

        # Get list of members who declined
        declines = db.execute(
            "SELECT m.name FROM event_declines ed JOIN members m ON ed.member_id=m.id WHERE ed.event_id=?",
            (event_dict['id'],)
        ).fetchall()
        event_dict['declines_list'] = [dict(d)['name'] for d in declines]

        return event_dict
    
    # Enrich upcoming events
    upcoming_list = [enrich_event(event, include_user_status=True) for event in upcoming_events]
    
    # Enrich past events
    past_list = [enrich_event(event, include_user_status=False) for event in past_events]
    
    db.close()
    
    return render_template('member_events.html', 
        upcoming_events=upcoming_list,
        past_events=past_list,
        username=get_member_name(),
        is_board=is_board_member())

@app.route('/members/events/create', methods=['GET'])
def members_events_create_page():
    """Show the create event form to any approved, logged-in member."""
    if not require_member_access():
        return redirect(url_for('login'))
    return render_template('member_create_event.html', username=session.get('username', ''))

@app.route('/members/events/create', methods=['POST'])
def members_events_create():
    """Create a new event for member, public, and/or family audiences."""
    if not require_member_access():
        return redirect(url_for('login'))
    
    title = request.form.get('title', '').strip()
    description = request.form.get('description', '').strip()
    location = request.form.get('location', '').strip()
    event_date = request.form.get('event_date', '').strip()
    event_time = request.form.get('event_time', '').strip()
    signup_enabled = 1 if request.form.get('signup_enabled') else 0
    
    # Build visibility string
    visibility_targets = []
    if request.form.get('visibility_public_homepage'):
        visibility_targets.append('public_homepage')
    if request.form.get('visibility_member_portal'):
        visibility_targets.append('member_portal')
    if request.form.get('visibility_family_section'):
        visibility_targets.append('family_section')
    visibility = ','.join(visibility_targets) if visibility_targets else 'member_portal'
    event_type = 'public' if 'public_homepage' in visibility_targets else 'member'
    
    if not all([title, event_date, location]):
        flash('Please fill in all required fields.', 'error')
        return redirect(url_for('members_events'))

    if not _valid_event_datetime(event_date, event_time):
        flash('Enter a valid date and time.', 'error')
        return redirect(url_for('members_events'))

    db = get_db()
    db.execute("""
        INSERT INTO events (title, description, location, event_date, event_time, event_type, signup_enabled, visibility, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (title, description, location, event_date, event_time, event_type, signup_enabled, visibility, get_member_id()))
    db.commit()
    db.close()
    
    send_push_notification('events', 'New Event Posted', title)
    
    flash('Event created successfully!', 'success')
    return redirect(url_for('members_events'))

@app.route('/members/events/signup', methods=['POST'])
def members_events_signup():
    """Sign up for an event"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    event_id = request.form.get('event_id', '').strip()
    note = request.form.get('note', '').strip()
    member_id = get_member_id()

    if not event_id:
        flash('Invalid event.', 'error')
        return redirect(url_for('members_events'))
    
    db = get_db()
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            event = get_member_visible_event(db, event_id)
            if not event or not event['signup_enabled']:
                flash('Event not found or signup is unavailable.', 'error')
                return redirect(url_for('members_events'))
            db.execute('DELETE FROM event_declines WHERE event_id=? AND member_id=?', (event_id, member_id))
            db.execute("""INSERT INTO event_signups (event_id, member_id, note)
                SELECT ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM event_signups WHERE event_id=? AND member_id=?)""",
                (event_id, member_id, note, event_id, member_id))
    finally:
        db.close()

    flash('You have signed up for the event!', 'success')
    return redirect(url_for('members_events_detail', event_id=event_id))

@app.route('/members/events/unsignup', methods=['POST'])
def members_events_unsignup():
    """Cancel signup for an event"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    event_id = request.form.get('event_id', '').strip()
    member_id = get_member_id()
    
    if not event_id:
        flash('Invalid event.', 'error')
        return redirect(url_for('members_events'))
    
    db = get_db()
    if not get_member_visible_event(db, event_id):
        db.close()
        flash('Event not found.', 'error')
        return redirect(url_for('members_events'))
    db.execute(
        "DELETE FROM event_signups WHERE event_id=? AND member_id=?",
        (event_id, member_id)
    )
    db.commit()
    db.close()
    
    flash('You have cancelled your signup.', 'success')
    return redirect(url_for('members_events_detail', event_id=event_id))

@app.route('/members/events/cant-make-it', methods=['POST'])
def members_events_cant_make_it():
    """Toggle can't-make-it status for an event"""
    if not require_member_access():
        return redirect(url_for('login'))

    event_id = request.form.get('event_id')
    member_id = get_member_id()

    if not event_id:
        flash('Invalid event.', 'error')
        return redirect(url_for('members_events'))

    db = get_db()

    if not get_member_visible_event(db, event_id):
        db.close()
        flash('Event not found.', 'error')
        return redirect(url_for('members_events'))

    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            # Remove any existing signup first (can't be both signed up and declined)
            db.execute("DELETE FROM event_signups WHERE event_id=? AND member_id=?", (event_id, member_id))

            # Toggle decline
            existing = db.execute(
                "SELECT id FROM event_declines WHERE event_id=? AND member_id=?",
                (event_id, member_id)
            ).fetchone()

            if existing:
                db.execute("DELETE FROM event_declines WHERE event_id=? AND member_id=?", (event_id, member_id))
            else:
                db.execute(
                    "INSERT INTO event_declines (event_id, member_id) VALUES (?, ?)",
                    (event_id, member_id)
                )


    finally:
        db.close()

    return redirect(url_for('members_events'))

@app.route('/members/events/<int:event_id>/cant-make-it', methods=['POST'])
def members_event_detail_cant_make_it(event_id):
    """Toggle can't-make-it from the event detail page"""
    if not require_member_access():
        return redirect(url_for('login'))

    member_id = get_member_id()
    db = get_db()

    if not get_member_visible_event(db, event_id):
        db.close()
        flash('Event not found.', 'error')
        return redirect(url_for('members_events'))

    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            # Remove any existing signup
            db.execute("DELETE FROM event_signups WHERE event_id=? AND member_id=?", (event_id, member_id))

            # Toggle decline
            existing = db.execute(
                "SELECT id FROM event_declines WHERE event_id=? AND member_id=?",
                (event_id, member_id)
            ).fetchone()

            if existing:
                db.execute("DELETE FROM event_declines WHERE event_id=? AND member_id=?", (event_id, member_id))
            else:
                db.execute(
                    "INSERT INTO event_declines (event_id, member_id) VALUES (?, ?)",
                    (event_id, member_id)
                )


    finally:
        db.close()

    return redirect(url_for('members_events_detail', event_id=event_id))

@app.route('/members/events/<int:event_id>')
def members_events_detail(event_id):
    """Show event detail page with signups and message board"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    db = get_db()
    
    # Fetch event by ID
    event = get_member_visible_event(db, event_id)
    
    if not event:
        flash('Event not found.', 'error')
        db.close()
        return redirect(url_for('members_events'))
    
    event_dict = dict(event)
    
    # Check if current member is signed up
    member_id = get_member_id()
    user_signup = db.execute(
        "SELECT note FROM event_signups WHERE event_id=? AND member_id=?",
        (event_id, member_id)
    ).fetchone()
    
    event_dict['user_signed_up'] = user_signup is not None
    event_dict['user_note'] = user_signup['note'] if user_signup else ''
    
    # Fetch all signups with member names and notes
    signups = db.execute(
        "SELECT m.name, es.note FROM event_signups es JOIN members m ON es.member_id=m.id WHERE es.event_id=?",
        (event_id,)
    ).fetchall()
    signups_list = [dict(s) for s in signups]
    
    # Check if current member declined
    user_decline = db.execute(
        "SELECT id FROM event_declines WHERE event_id=? AND member_id=?",
        (event_id, member_id)
    ).fetchone()
    event_dict['user_declined'] = user_decline is not None

    # Fetch all declines with member names
    declines = db.execute(
        "SELECT m.name FROM event_declines ed JOIN members m ON ed.member_id=m.id WHERE ed.event_id=?",
        (event_id,)
    ).fetchall()
    declines_list = [dict(d)['name'] for d in declines]

    # Fetch all messages with member names and timestamps
    author_column, content_column = event_message_schema(db)
    messages = db.execute(
        "SELECT em.id, em.event_id, em.{author_column} AS member_id, em.{content_column} AS message, em.created_at, m.name FROM event_messages em JOIN members m ON em.{author_column}=m.id WHERE em.event_id=? ORDER BY em.id ASC".format(author_column=author_column, content_column=content_column),
        (event_id,)
    ).fetchall()
    messages_list = [format_event_message(m) for m in messages]
    
    # Check if current user is board member
    is_board = session.get('role') in ('board_member', 'admin', 'super_admin')
    
    db.close()
    
    return render_template('member_event_detail.html',
        event=event_dict,
        signups=signups_list,
        messages=messages_list,
        user_signed_up=event_dict['user_signed_up'],
        user_note=event_dict['user_note'],
        declines=declines_list,
        user_declined=event_dict['user_declined'],
        is_board=is_board,
        username=get_member_name())

@app.route('/members/events/<int:event_id>/message', methods=['POST'])
def members_events_post_message(event_id):
    """Post a message to event discussion board"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    message = request.form.get('message', '').strip()
    
    if not message:
        flash('Message cannot be empty.', 'error')
        return redirect(url_for('members_events_detail', event_id=event_id))
    
    db = get_db()
    
    # Verify event exists
    event = get_member_visible_event(db, event_id)
    if not event:
        flash('Event not found.', 'error')
        db.close()
        return redirect(url_for('members_events'))
    
    # Insert message
    author_column, content_column = event_message_schema(db)
    cursor = db.execute(
        "INSERT INTO event_messages (event_id, {author_column}, {content_column}) VALUES (?, ?, ?)".format(author_column=author_column, content_column=content_column),
        (event_id, get_member_id(), message)
    )
    message_id = cursor.lastrowid
    db.commit()
    new_message = get_event_message(db, message_id)
    db.close()

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(success=True, message=new_message)
    
    flash('Message posted!', 'success')
    return redirect(url_for('members_events_detail', event_id=event_id))

@app.route('/members/events/<int:event_id>/messages')
def members_event_messages(event_id):
    """Return newer event discussion messages for live updates."""
    if not require_member_access():
        return jsonify(success=False, error='Login required'), 401

    after_id = request.args.get('after_id', '0')
    try:
        after_id = int(after_id)
    except ValueError:
        after_id = 0

    db = get_db()
    if not get_member_visible_event(db, event_id):
        db.close()
        return jsonify(success=False, error='Event not found'), 404
    author_column, content_column = event_message_schema(db)
    rows = db.execute("""
        SELECT em.id, em.event_id, em.{author_column} AS member_id,
               em.{content_column} AS message, em.created_at, m.name
        FROM event_messages em
        JOIN members m ON em.{author_column} = m.id
        WHERE em.event_id = ? AND em.id > ?
        ORDER BY em.id ASC
        LIMIT 100
    """.format(author_column=author_column, content_column=content_column), (event_id, after_id)).fetchall()
    messages = [format_event_message(row) for row in rows]
    db.close()
    return jsonify(success=True, messages=messages)

@app.route('/members/events/<int:event_id>/edit-note', methods=['POST'])
def members_events_edit_note(event_id):
    """Update signup note for an event"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    note = request.form.get('note', '').strip()
    member_id = get_member_id()
    
    db = get_db()
    
    # Verify event exists
    event = get_member_visible_event(db, event_id)
    if not event:
        flash('Event not found.', 'error')
        db.close()
        return redirect(url_for('members_events'))
    
    # Verify member is signed up
    signup = db.execute(
        "SELECT id FROM event_signups WHERE event_id=? AND member_id=?",
        (event_id, member_id)
    ).fetchone()
    
    if not signup:
        flash('You are not signed up for this event.', 'error')
        db.close()
        return redirect(url_for('members_events_detail', event_id=event_id))
    
    # Update note
    db.execute(
        "UPDATE event_signups SET note=? WHERE event_id=? AND member_id=?",
        (note, event_id, member_id)
    )
    db.commit()
    db.close()
    
    flash('Note updated!', 'success')
    return redirect(url_for('members_events_detail', event_id=event_id))

@app.route('/members/events/supply', methods=['POST'])
def members_events_supply():
    """Add a supply item to an event (board+ only)"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    if not is_board_member():
        flash('Only board members can add supplies.', 'error')
        return redirect(url_for('members_events'))
    
    event_id = request.form.get('event_id', '').strip()
    supply_item = request.form.get('supply_item', '').strip()
    
    if not event_id or not supply_item:
        flash('Please fill in all fields.', 'error')
        return redirect(url_for('members_events'))
    
    db = get_db()
    event = get_member_visible_event(db, event_id)
    
    if not event:
        flash('Event not found.', 'error')
        db.close()
        return redirect(url_for('members_events'))
    
    # Parse existing supplies
    supplies = []
    if event['supplies']:
        try:
            supplies = json.loads(event['supplies'])
        except:
            supplies = []
    
    # Add new supply
    if supply_item not in supplies:
        supplies.append(supply_item)
    
    # Update event
    db.execute(
        "UPDATE events SET supplies=? WHERE id=?",
        (json.dumps(supplies), event_id)
    )
    db.commit()
    db.close()
    
    flash('Supply item added!', 'success')
    return redirect(url_for('members_events'))

# ========== GENERAL MEMBERSHIP MEETINGS ==========

@app.route('/members/meetings/create', methods=['GET'])
def members_meetings_create_page():
    """Show the create general membership meeting form (all members can view, but only board can submit)"""
    if not require_member_access():
        return redirect(url_for('login'))
    return render_template('member_create_meeting.html',
        username=session.get('username', ''),
        is_board=is_board_member())

@app.route('/members/meetings/create', methods=['POST'])
def members_meetings_create():
    """Create a new general membership meeting (board+ only)"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    if not is_board_member():
        flash('Only board members can schedule General Membership Meetings.', 'error')
        return redirect(url_for('members_meetings_create_page'))
    
    meeting_date = request.form.get('meeting_date', '').strip()
    meeting_time = request.form.get('meeting_time', '').strip()
    location = request.form.get('location', '').strip()
    agenda = request.form.get('agenda', '').strip()
    
    if not all([meeting_date, meeting_time, location]):
        flash('Date, time, and location are required.', 'error')
        return redirect(url_for('members_meetings_create_page'))
    
    db = get_db()
    db.execute(
        "INSERT INTO general_meetings (meeting_date, meeting_time, location, agenda, created_by) VALUES (?, ?, ?, ?, ?)",
        (meeting_date, meeting_time, location, agenda, get_member_id())
    )
    db.commit()
    db.close()
    
    send_push_notification('meetings', '📢 Membership Meeting', f"A new meeting has been scheduled")
    
    flash('General Membership Meeting scheduled!', 'success')
    return redirect(url_for('members_events'))

# ========== PART D: Member Chat ==========
@app.route('/members/chat')
def members_chat():
    """Show member chat"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    db = get_db()
    # Fetch the newest 50 messages, then display them oldest-to-newest.
    messages = db.execute("""
        SELECT * FROM (
            SELECT cm.*, m.name as member_name
            FROM chat_messages cm
            LEFT JOIN members m ON cm.member_id = m.id
            ORDER BY cm.id DESC
            LIMIT 50
        )
        ORDER BY id ASC
    """).fetchall()
    
    messages_list = [format_member_chat_message(m) for m in messages]
    db.close()
    
    return render_template('chat.html',
        messages=messages_list,
        username=get_member_name(),
        can_manage_chat=is_admin())

@app.route('/members/chat/send', methods=['POST'])
def members_chat_send():
    """Send a chat message"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    message = request.form.get('message', '').strip()
    
    if not message:
        flash('Please enter a message.', 'error')
        return redirect(url_for('members_chat'))
    
    db = get_db()
    cursor = db.execute("""
        INSERT INTO chat_messages (member_id, message)
        VALUES (?, ?)
    """, (get_member_id(), message))
    message_id = cursor.lastrowid
    db.commit()
    notify_mentions(message, get_member_id(), 'Members Chat')
    sent_message = get_member_chat_message(db, message_id)
    db.close()
    
    message_snippet = message[:100]
    send_push_notification('member_chat', 'New Member Chat', message_snippet, exclude_user_id=get_member_id())

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(success=True, message=sent_message)
    
    return redirect(url_for('members_chat'))

@app.route('/members/chat/<int:message_id>/delete', methods=['POST'])
@require_role('admin', 'super_admin')
def members_chat_delete(message_id):
    """Delete a member chat message (admin only)."""
    db = get_db()
    message = db.execute(
        "SELECT id FROM chat_messages WHERE id = ?",
        (message_id,)
    ).fetchone()

    if not message:
        db.close()
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify(success=False, error='Message not found'), 404
        flash('That chat message no longer exists.', 'error')
        return redirect(url_for('members_chat'))

    db.execute("DELETE FROM chat_messages WHERE id = ?", (message_id,))
    db.commit()
    db.close()

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(success=True, message_id=message_id)

    flash('Chat message deleted.', 'success')
    return redirect(url_for('members_chat'))

@app.route('/members/chat/messages')
def members_chat_messages():
    """Return recent member chat messages for live updates."""
    if not require_member_access():
        return jsonify(success=False, error='Login required'), 401

    after_id = request.args.get('after_id', '0')
    try:
        after_id = int(after_id)
    except ValueError:
        after_id = 0

    db = get_db()
    if after_id > 0:
        rows = db.execute("""
            SELECT cm.*, m.name as member_name
            FROM chat_messages cm
            LEFT JOIN members m ON cm.member_id = m.id
            WHERE cm.id > ?
            ORDER BY cm.id ASC
            LIMIT 100
        """, (after_id,)).fetchall()
    else:
        rows = db.execute("""
            SELECT * FROM (
                SELECT cm.*, m.name as member_name
                FROM chat_messages cm
                LEFT JOIN members m ON cm.member_id = m.id
                ORDER BY cm.id DESC
                LIMIT 50
            )
            ORDER BY id ASC
        """).fetchall()

    messages = [format_member_chat_message(row) for row in rows]
    db.close()
    return jsonify(success=True, messages=messages)

# ========== MEMBER PROFILE ==========

@app.route('/members/profile', methods=['GET', 'POST'])
def member_profile():
    """Member profile page — view and edit personal info"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    db = get_db()
    
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        rank = request.form.get('rank', '').strip()
        shift = request.form.get('shift', '').strip()
        years_of_service = request.form.get('years_of_service', '').strip()
        
        if not name:
            flash('Name cannot be empty.', 'error')
            return redirect(url_for('member_profile'))
        
        try:
            years_int = int(years_of_service) if years_of_service else None
        except ValueError:
            years_int = None
        
        db.execute(
            "UPDATE members SET name = ?, rank = ?, shift = ?, years_of_service = ? WHERE id = ?",
            (name, rank or None, shift or None, years_int, session['user_id'])
        )
        db.commit()
        db.close()
        
        session['username'] = name
        flash('Profile updated successfully!', 'success')
        return redirect(url_for('member_profile'))
    
    member = db.execute(
        "SELECT id, name, email, rank, shift, years_of_service, badge_number, profile_photo FROM members WHERE id = ?",
        (session['user_id'],)
    ).fetchone()
    db.close()
    
    return render_template('member_profile.html',
        member=dict(member) if member else {},
        username=session.get('username', ''),
        role=session.get('role', 'member')
    )

# ========== MEMBER DOCUMENTS ==========

# Reviewed preview assets are explicit, source-bound, and never generated on request.
# The original document URLs and records remain the source of truth.
DOCUMENT_PREVIEWS = {
    '/static/documents/Cancer_Screening_reimbursement_form_3-3-26.docx': {
        'source': 'static/documents/Cancer_Screening_reimbursement_form_3-3-26.docx',
        'sha256': '7d97ef2200f98ef81e7bd3258a6924120ebe34878ffc5879ee2193fa383826f7',
        'pdf': 'cancer-screening.pdf', 'pages': ['cancer-screening-page-1.png'],
        'text': 'cancer-screening.txt',
    },
    '/static/documents/77a1e44e9067450eacc22cf3162014b0_Overtime_scenarios.docx': {
        'source': 'static/documents/77a1e44e9067450eacc22cf3162014b0_Overtime_scenarios.docx',
        'sha256': '71b1a06fe62ffbae6275581a57166520fd1e3a548973d3ecf1612a7f33c817f2',
        'pdf': 'overtime-scenarios.pdf',
        'pages': ['overtime-scenarios-page-1.png', 'overtime-scenarios-page-2.png'],
        'text': 'overtime-scenarios.txt',
    },
}
DOCUMENT_PREVIEW_FOLDER = os.path.join(app.root_path, 'member_tools', 'document_previews')


def reviewed_document_preview(url):
    preview = DOCUMENT_PREVIEWS.get(url)
    if not preview:
        return None
    # Only manifest entries are read; neither database URLs nor request paths form paths.
    source = os.path.join(PRIVATE_STORAGE, preview['source'][len('static/'):])
    if not os.path.isfile(source):
        source = os.path.join(app.root_path, preview['source'])
    assets = [preview['pdf'], preview['text'], *preview['pages']]
    try:
        if not preview['pages'] or not all(
            os.path.isfile(os.path.join(DOCUMENT_PREVIEW_FOLDER, name)) for name in assets
        ):
            return None
        with open(source, 'rb') as original:
            if hashlib.sha256(original.read()).hexdigest() != preview['sha256']:
                return None
    except OSError:
        return None
    return preview


def get_general_document(doc_id):
    db = get_db()
    try:
        return db.execute("""SELECT id, title, description, url, added_by, created_at
            FROM member_documents WHERE id = ? AND COALESCE(category, 'general') = 'general'""",
            (doc_id,)).fetchone()
    finally:
        db.close()



@app.route('/members/documents')
def member_documents():
    """View member documents - members only"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    db = get_db()
    documents = db.execute("""
        SELECT id, title, description, url, added_by, created_at
        FROM member_documents
        WHERE COALESCE(category, 'general') = 'general'
        ORDER BY created_at DESC
    """).fetchall()
    db.close()
    
    documents = [dict(d) for d in documents]
    for document in documents:
        document['has_preview'] = reviewed_document_preview(document['url']) is not None

    return render_template('member_documents.html',
        documents=documents,
        username=session.get('username', ''),
        role=session.get('role', 'member')
    )

@app.route('/members/documents/<int:doc_id>/view')
def view_member_document(doc_id):
    if not require_member_access():
        return redirect(url_for('login'))
    document = get_general_document(doc_id)
    if document is None:
        abort(404)
    document = dict(document)
    preview = reviewed_document_preview(document['url'])
    text_content = None
    if preview:
        try:
            with open(os.path.join(DOCUMENT_PREVIEW_FOLDER, preview['text']), encoding='utf-8') as text_file:
                text_content = text_file.read()
        except (OSError, UnicodeError):
            preview = None
    response = app.make_response(render_template('member_document_view.html', document=document,
                                                 preview=preview, text_content=text_content))
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@app.route('/members/documents/<int:doc_id>/preview/<filename>')
def member_document_preview_asset(doc_id, filename):
    if not require_member_access():
        return redirect(url_for('login'))
    document = get_general_document(doc_id)
    if document is None:
        abort(404)
    preview = reviewed_document_preview(document['url'])
    if not preview or filename not in [preview['pdf'], *preview['pages']]:
        abort(404)
    response = send_from_directory(DOCUMENT_PREVIEW_FOLDER, filename,
                                   as_attachment=filename == preview['pdf'])
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@app.route('/members/documents/union-meeting-minutes')
def union_meeting_minutes():
    """View union meeting minutes - members only."""
    if not require_member_access():
        return redirect(url_for('login'))

    db = get_db()
    documents = db.execute("""
        SELECT id, title, description, url, added_by, created_at
        FROM member_documents
        WHERE category = 'union_meeting_minutes'
        ORDER BY created_at DESC
    """).fetchall()
    db.close()

    return render_template('union_meeting_minutes.html',
        documents=[dict(d) for d in documents],
        username=session.get('username', ''),
        role=session.get('role', 'member')
    )

@app.route('/members/documents/add', methods=['POST'])
def add_document():
    """Add a new document - all members"""
    if not require_member_access():
        return redirect(url_for('login'))
    
    title = request.form.get('title', '').strip()
    description = request.form.get('description', '').strip()
    file = request.files.get('file')
    
    if not title:
        flash('Title is required.', 'error')
        return redirect(url_for('member_documents'))
    
    # Documents are uploaded files only. Legacy external-URL records remain viewable.
    if file and file.filename:
        # File upload
        from werkzeug.utils import secure_filename
        import os
        
        filename = secure_filename(file.filename)
        if not filename:
            flash('Invalid filename.', 'error')
            return redirect(url_for('member_documents'))
        
        extension = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
        if extension not in DOCUMENT_EXTENSIONS:
            flash('Unsupported file type. Use PDF, Word, Excel, or an image.', 'error')
            return redirect(url_for('member_documents'))
        file.stream.seek(0, os.SEEK_END); size = file.stream.tell(); file.stream.seek(0)
        if size > DOCUMENT_MAX_BYTES:
            flash('Document is too large. Maximum size is 10 MB.', 'error')
            return redirect(url_for('member_documents'))
        filename = f"{uuid.uuid4().hex}_{filename}"
        documents_dir = os.path.join(PRIVATE_STORAGE, 'documents')
        os.makedirs(documents_dir, exist_ok=True)
        
        file_path = os.path.join(documents_dir, filename)
        file.save(file_path)
        
        # Store the relative URL path
        url = f'/static/documents/{filename}'
    else:
        flash('Please upload a file.', 'error')
        return redirect(url_for('member_documents'))
    
    db = get_db()
    db.execute("""
        INSERT INTO member_documents (title, description, url, added_by)
        VALUES (?, ?, ?, ?)
    """, (title, description if description else None, url, session['user_id']))
    db.commit()
    db.close()
    
    flash('Document added.', 'success')
    return redirect(url_for('member_documents'))

@app.route('/members/documents/<int:doc_id>/delete', methods=['POST'])
def delete_document(doc_id):
    """Delete a document - owner or admin only."""
    if not require_member_access():
        return redirect(url_for('login'))
    
    db = get_db()
    document = db.execute("SELECT * FROM member_documents WHERE id=?", (doc_id,)).fetchone()
    if not document or not (is_admin() or document['added_by'] == get_member_id()):
        db.close(); flash('You can only delete documents you added.', 'error'); return redirect(url_for('member_documents'))
    if document['url'].startswith('/static/documents/'):
        remove_private_and_legacy(document['url'][len('/static/'):])
    db.execute("DELETE FROM member_documents WHERE id = ?", (doc_id,))
    db.commit()
    db.close()
    
    flash('Document removed.', 'success')
    return redirect(url_for('member_documents'))

@app.route('/members/documents/<int:doc_id>/edit', methods=['POST'])
def edit_document(doc_id):
    if not require_member_access(): return redirect(url_for('login'))
    title = request.form.get('title', '').strip(); description = request.form.get('description', '').strip()
    if not title: flash('Title is required.', 'error'); return redirect(url_for('member_documents'))
    db = get_db(); document = db.execute("SELECT added_by FROM member_documents WHERE id=?", (doc_id,)).fetchone()
    if not document or not (is_admin() or document['added_by'] == get_member_id()):
        db.close(); flash('You can only edit documents you added.', 'error'); return redirect(url_for('member_documents'))
    db.execute("UPDATE member_documents SET title=?, description=? WHERE id=?", (title, description or None, doc_id))
    db.commit(); db.close(); flash('Document updated.', 'success'); return redirect(url_for('member_documents'))

# ========== DISCUSSIONS BOARD ==========

@app.route('/family/discussions')
def family_discussions():
    """Show discussion categories"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    # Pending family cannot access discussions
    if session.get('status') == 'pending':
        flash('Pending members do not have access to discussions.', 'error')
        return redirect(url_for('family_home'))
    
    db = get_db()
    
    # Get family-scoped categories only
    categories = db.execute("""
        SELECT * FROM discussion_categories WHERE section = 'family' ORDER BY sort_order ASC
    """).fetchall()
    
    # Get post counts and last activity for each category
    cats_with_stats = []
    for cat in categories:
        cat_dict = dict(cat)
        post_count = db.execute(
            "SELECT COUNT(*) FROM discussion_posts WHERE category_id = ? AND hidden = 0",
            (cat['id'],)
        ).fetchone()[0]
        
        last_post = db.execute("""
            SELECT created_at FROM discussion_posts 
            WHERE category_id = ? AND hidden = 0
            ORDER BY created_at DESC LIMIT 1
        """, (cat['id'],)).fetchone()
        
        cat_dict['post_count'] = post_count
        cat_dict['last_activity'] = last_post['created_at'] if last_post else None
        cats_with_stats.append(cat_dict)
    
    # Get recent posts across all categories (last 5)
    recent_posts = db.execute("""
        SELECT dp.id, dp.title, dp.created_at, m.name as author_name, dc.name as category_name,
               (SELECT COUNT(*) FROM discussion_comments WHERE post_id = dp.id AND hidden = 0) as comment_count
        FROM discussion_posts dp
        LEFT JOIN members m ON dp.author_id = m.id
        LEFT JOIN discussion_categories dc ON dp.category_id = dc.id
        WHERE dp.hidden = 0 AND dp.archived = 0 AND dc.section = 'family'
        ORDER BY dp.created_at DESC LIMIT 5
    """).fetchall()
    
    db.close()
    
    return render_template('family_discussions.html',
                         categories=cats_with_stats,
                         recent_posts=[dict(p) for p in recent_posts],
                         username=session.get('username', ''),
                         role=session.get('role', 'member'))

@app.route('/family/discussions/<category_slug>')
def family_discussion_category(category_slug):
    """Show posts in a discussion category"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    if session.get('status') == 'pending':
        flash('Pending members do not have access to discussions.', 'error')
        return redirect(url_for('family_home'))
    
    db = get_db()
    
    # Get category
    category = db.execute(
        "SELECT * FROM discussion_categories WHERE slug = ? AND section = 'family'",
        (category_slug,)
    ).fetchone()
    
    if not category:
        flash('Category not found.', 'error')
        db.close()
        return redirect(url_for('family_discussions'))
    
    # Pagination
    page = request.args.get('page', 1, type=int)
    per_page = 20
    offset = (page - 1) * per_page
    
    # Get posts for this category
    posts = db.execute("""
        SELECT dp.id, dp.title, dp.created_at, dp.expires_at, dp.locked, dp.archived,
               m.name as author_name, m.profile_photo,
               (SELECT COUNT(*) FROM discussion_comments WHERE post_id = dp.id AND hidden = 0) as comment_count,
               (SELECT COUNT(*) FROM discussion_reactions WHERE post_id = dp.id AND reaction_type = 'like') as like_count,
               (SELECT COUNT(*) FROM discussion_reactions WHERE post_id = dp.id AND reaction_type = 'heart') as heart_count
        FROM discussion_posts dp
        LEFT JOIN members m ON dp.author_id = m.id
        WHERE dp.category_id = ? AND dp.hidden = 0 AND dp.archived = 0
        ORDER BY dp.created_at DESC
        LIMIT ? OFFSET ?
    """, (category['id'], per_page, offset)).fetchall()
    
    # Get total count for pagination
    total = db.execute(
        "SELECT COUNT(*) FROM discussion_posts WHERE category_id = ? AND hidden = 0 AND archived = 0",
        (category['id'],)
    ).fetchone()[0]
    
    total_pages = (total + per_page - 1) // per_page
    
    db.close()
    
    return render_template('family_discussion_category.html',
                         category=dict(category),
                         posts=[dict(p) for p in posts],
                         page=page,
                         total_pages=total_pages,
                         username=session.get('username', ''),
                         role=session.get('role', 'member'))

@app.route('/family/discussions/post/new', methods=['GET', 'POST'])
def new_discussion_post():
    """Create a new discussion post"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    if session.get('status') == 'pending':
        flash('Pending members cannot create discussion posts.', 'error')
        return redirect(url_for('family_home'))
    
    db = get_db()
    
    if request.method == 'POST':
        category_id = request.form.get('category_id', type=int)
        title = request.form.get('title', '').strip()
        body = request.form.get('body', '').strip()
        
        if not category_id or not title or not body:
            flash('Title and body are required.', 'error')
            return redirect(url_for('new_discussion_post'))
        
        # Get category to check expiry settings
        category = db.execute(
            "SELECT expiry_days FROM discussion_categories WHERE id = ? AND section = 'family'",
            (category_id,)
        ).fetchone()
        
        if not category:
            db.close()
            abort(404)
        expires_at = None
        if category['expiry_days']:
            from datetime import timedelta
            expires_at = (datetime.now() + timedelta(days=category['expiry_days'])).isoformat()
        
        # Insert post
        db.execute("""
            INSERT INTO discussion_posts (category_id, author_id, title, body, expires_at)
            VALUES (?, ?, ?, ?, ?)
        """, (category_id, get_member_id(), title, body, expires_at))
        db.commit()
        db.close()
        
        send_push_notification('family_discuss', 'New Family Discussion', title)
        
        flash('Post created successfully!', 'success')
        return redirect(url_for('family_discussions'))
    
    # GET: show form
    categories = db.execute(
        "SELECT id, name FROM discussion_categories WHERE section = 'family' ORDER BY sort_order ASC"
    ).fetchall()
    db.close()
    
    return render_template('family_discussion_post_new.html',
                         categories=[dict(c) for c in categories],
                         username=session.get('username', ''),
                         role=session.get('role', 'member'))

@app.route('/family/discussions/post/<int:post_id>')
def view_discussion_post(post_id):
    """View a single discussion post with comments"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    if session.get('status') == 'pending':
        flash('Pending members do not have access to discussions.', 'error')
        return redirect(url_for('family_home'))
    
    db = get_db()
    
    # Get post
    post = db.execute("""
        SELECT dp.*, m.name as author_name, m.profile_photo, m.id as author_id,
               dc.name as category_name, dc.slug as category_slug
        FROM discussion_posts dp
        LEFT JOIN members m ON dp.author_id = m.id
        LEFT JOIN discussion_categories dc ON dp.category_id = dc.id
        WHERE dp.id = ? AND dp.hidden = 0
    """, (post_id,)).fetchone()
    
    if not post:
        flash('Post not found.', 'error')
        db.close()
        return redirect(url_for('family_discussions'))
    
    post_dict = dict(post)
    
    # Get comments
    comments = db.execute("""
        SELECT dc.*, m.name as author_name, m.profile_photo, m.id as author_id,
               (SELECT COUNT(*) FROM discussion_reactions WHERE comment_id = dc.id AND reaction_type = 'like') as like_count,
               (SELECT COUNT(*) FROM discussion_reactions WHERE comment_id = dc.id AND reaction_type = 'heart') as heart_count,
               (SELECT COUNT(*) FROM discussion_reactions WHERE comment_id = dc.id AND member_id = ? AND reaction_type = 'like') as user_liked,
               (SELECT COUNT(*) FROM discussion_reactions WHERE comment_id = dc.id AND member_id = ? AND reaction_type = 'heart') as user_hearted
        FROM discussion_comments dc
        LEFT JOIN members m ON dc.author_id = m.id
        WHERE dc.post_id = ? AND dc.hidden = 0
        ORDER BY dc.created_at ASC
    """, (get_member_id(), get_member_id(), post_id)).fetchall()
    
    # Get post reactions
    post_likes = db.execute(
        "SELECT COUNT(*) FROM discussion_reactions WHERE post_id = ? AND reaction_type = 'like'",
        (post_id,)
    ).fetchone()[0]
    post_hearts = db.execute(
        "SELECT COUNT(*) FROM discussion_reactions WHERE post_id = ? AND reaction_type = 'heart'",
        (post_id,)
    ).fetchone()[0]
    user_liked_post = db.execute(
        "SELECT COUNT(*) FROM discussion_reactions WHERE post_id = ? AND member_id = ? AND reaction_type = 'like'",
        (post_id, get_member_id())
    ).fetchone()[0]
    user_hearted_post = db.execute(
        "SELECT COUNT(*) FROM discussion_reactions WHERE post_id = ? AND member_id = ? AND reaction_type = 'heart'",
        (post_id, get_member_id())
    ).fetchone()[0]
    
    post_dict['likes'] = post_likes
    post_dict['hearts'] = post_hearts
    post_dict['user_liked'] = bool(user_liked_post)
    post_dict['user_hearted'] = bool(user_hearted_post)
    
    db.close()
    
    return render_template('family_discussion_post.html',
                         post=post_dict,
                         comments=[dict(c) for c in comments],
                         username=session.get('username', ''),
                         role=session.get('role', 'member'),
                         is_admin=is_admin())

@app.route('/family/discussions/post/<int:post_id>/comment', methods=['POST'])
def add_discussion_comment(post_id):
    """Add a comment to a discussion post"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    if session.get('status') == 'pending':
        flash('Pending members cannot comment.', 'error')
        return redirect(request.referrer or url_for('family_home'))
    
    body = request.form.get('body', '').strip()
    if not body:
        flash('Comment body cannot be empty.', 'error')
        return redirect(request.referrer or url_for('family_home'))
    
    db = get_db()
    
    # Check if post exists
    post = db.execute("SELECT id FROM discussion_posts WHERE id = ? AND hidden = 0", (post_id,)).fetchone()
    if not post:
        flash('Post not found.', 'error')
        db.close()
        return redirect(url_for('family_discussions'))
    
    # Handle optional image upload
    image_filename = None
    if 'image' in request.files:
        file = request.files['image']
        if file and file.filename and allowed_file(file.filename):
            os.makedirs(DISCUSSION_ATTACHMENTS_FOLDER, exist_ok=True)
            filename = secure_filename(file.filename)
            import time
            filename = f"{post_id}_{int(time.time())}_{filename}"
            try:
                file.save(os.path.join(DISCUSSION_ATTACHMENTS_FOLDER, filename))
                image_filename = filename
            except:
                pass
    
    # Insert comment
    cursor = db.execute("""
        INSERT INTO discussion_comments (post_id, author_id, body, image_filename)
        VALUES (?, ?, ?, ?)
    """, (post_id, get_member_id(), body, image_filename))
    comment_id = cursor.lastrowid
    db.commit()
    notify_mentions(body, get_member_id(), 'Family Discussion')
    
    # Send notification to post author
    post_row = db.execute("SELECT author_id, title FROM discussion_posts WHERE id = ?", (post_id,)).fetchone()
    if post_row and post_row['author_id'] != get_member_id():
        commenter = session.get('username', 'Someone')
        send_push_to_user(post_row['author_id'], '💬 New Reply', f"{commenter} replied to your post: {post_row['title'][:50]}")
    
    new_comment = get_family_discussion_comment(db, comment_id)
    db.close()

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(success=True, comment=new_comment)
    
    flash('Comment added!', 'success')
    return redirect(url_for('view_discussion_post', post_id=post_id))

@app.route('/family/discussions/post/<int:post_id>/comments')
def family_discussion_comments(post_id):
    """Return newer family discussion comments for live replies."""
    if not require_family_access():
        return jsonify(success=False, error='Login required'), 401

    after_id = request.args.get('after_id', '0')
    try:
        after_id = int(after_id)
    except ValueError:
        after_id = 0

    db = get_db()
    rows = db.execute("""
        SELECT dc.*, m.name as author_name, m.profile_photo, m.id as author_id,
               (SELECT COUNT(*) FROM discussion_reactions WHERE comment_id = dc.id AND reaction_type = 'like') as like_count,
               (SELECT COUNT(*) FROM discussion_reactions WHERE comment_id = dc.id AND reaction_type = 'heart') as heart_count,
               (SELECT COUNT(*) FROM discussion_reactions WHERE comment_id = dc.id AND member_id = ? AND reaction_type = 'like') as user_liked,
               (SELECT COUNT(*) FROM discussion_reactions WHERE comment_id = dc.id AND member_id = ? AND reaction_type = 'heart') as user_hearted
        FROM discussion_comments dc
        LEFT JOIN members m ON dc.author_id = m.id
        WHERE dc.post_id = ? AND dc.hidden = 0 AND dc.id > ?
        ORDER BY dc.id ASC
        LIMIT 100
    """, (get_member_id(), get_member_id(), post_id, after_id)).fetchall()
    comments = [format_discussion_comment(row) for row in rows]
    db.close()
    return jsonify(success=True, comments=comments)

@app.route('/family/discussions/react', methods=['POST'])
def toggle_reaction():
    """Toggle a reaction on a post or comment"""
    if not require_family_access():
        return {'error': 'Not logged in'}, 401
    
    if session.get('status') == 'pending':
        return {'error': 'Pending members cannot react'}, 403
    
    data = request.get_json() or {}
    post_id = data.get('post_id')
    comment_id = data.get('comment_id')
    reaction_type = data.get('reaction_type', 'like')
    
    if not post_id and not comment_id:
        return {'error': 'post_id or comment_id required'}, 400
    
    if reaction_type not in ('like', 'heart'):
        return {'error': 'Invalid reaction type'}, 400
    
    db = get_db()
    
    # Check if reaction already exists
    existing = db.execute("""
        SELECT id FROM discussion_reactions 
        WHERE (post_id = ? OR comment_id = ?) 
        AND member_id = ? AND reaction_type = ?
    """, (post_id, comment_id, get_member_id(), reaction_type)).fetchone()
    
    if existing:
        # Remove reaction
        db.execute(
            "DELETE FROM discussion_reactions WHERE id = ?",
            (existing['id'],)
        )
    else:
        # Add reaction
        db.execute("""
            INSERT INTO discussion_reactions (post_id, comment_id, member_id, reaction_type)
            VALUES (?, ?, ?, ?)
        """, (post_id, comment_id, get_member_id(), reaction_type))
    
    db.commit()
    
    # Get updated counts
    likes = db.execute("""
        SELECT COUNT(*) FROM discussion_reactions 
        WHERE (post_id = ? OR comment_id = ?) AND reaction_type = 'like'
    """, (post_id, comment_id)).fetchone()[0]
    
    hearts = db.execute("""
        SELECT COUNT(*) FROM discussion_reactions 
        WHERE (post_id = ? OR comment_id = ?) AND reaction_type = 'heart'
    """, (post_id, comment_id)).fetchone()[0]
    
    user_reacted = bool(db.execute("""
        SELECT id FROM discussion_reactions 
        WHERE (post_id = ? OR comment_id = ?) 
        AND member_id = ? AND reaction_type = ?
    """, (post_id, comment_id, get_member_id(), reaction_type)).fetchone())
    
    db.close()
    
    return {
        'likes': likes,
        'hearts': hearts,
        'user_reacted': user_reacted
    }

@app.route('/family/discussions/post/<int:post_id>/delete', methods=['POST'])
@require_role('admin', 'super_admin')
def delete_discussion_post(post_id):
    """Delete a discussion post (admin only)"""
    db = get_db()
    db.execute("UPDATE discussion_posts SET hidden = 1 WHERE id = ?", (post_id,))
    db.commit()
    db.close()
    
    flash('Post deleted.', 'success')
    return redirect(url_for('family_discussions'))

@app.route('/family/discussions/post/<int:post_id>/lock', methods=['POST'])
@require_role('admin', 'super_admin')
def lock_discussion_post(post_id):
    """Lock/unlock a discussion post (admin only)"""
    db = get_db()
    
    # Get current locked status
    post = db.execute("SELECT locked FROM discussion_posts WHERE id = ?", (post_id,)).fetchone()
    if post:
        new_locked = 1 - post['locked']
        db.execute("UPDATE discussion_posts SET locked = ? WHERE id = ?", (new_locked, post_id))
        db.commit()
    
    db.close()
    
    flash('Post lock status updated.', 'success')
    return redirect(request.referrer or url_for('family_discussions'))

@app.route('/family/discussions/comment/<int:comment_id>/delete', methods=['POST'])
@require_role('admin', 'super_admin')
def delete_discussion_comment(comment_id):
    """Delete a discussion comment (admin only)"""
    db = get_db()
    
    # Get post_id for redirect
    comment = db.execute("SELECT post_id FROM discussion_comments WHERE id = ?", (comment_id,)).fetchone()
    post_id = comment['post_id'] if comment else None
    
    db.execute("UPDATE discussion_comments SET hidden = 1 WHERE id = ?", (comment_id,))
    db.commit()
    db.close()
    
    flash('Comment deleted.', 'success')
    if post_id:
        return redirect(url_for('view_discussion_post', post_id=post_id))
    return redirect(url_for('family_discussions'))

@app.route('/family/discussions/post/<int:post_id>/renew', methods=['POST'])
def renew_discussion_post(post_id):
    """Renew an expiring post (author or admin only)"""
    if not require_family_access():
        return redirect(url_for('login'))
    
    db = get_db()
    
    # Get post
    post = db.execute(
        "SELECT author_id, category_id, expires_at FROM discussion_posts WHERE id = ?",
        (post_id,)
    ).fetchone()
    
    if not post:
        flash('Post not found.', 'error')
        db.close()
        return redirect(url_for('family_discussions'))
    
    # Check permission (author or admin)
    if post['author_id'] != get_member_id() and not is_admin():
        flash('You do not have permission to renew this post.', 'error')
        db.close()
        return redirect(url_for('view_discussion_post', post_id=post_id))
    
    # Get category to get expiry days
    category = db.execute(
        "SELECT expiry_days FROM discussion_categories WHERE id = ?",
        (post['category_id'],)
    ).fetchone()
    
    if category and category['expiry_days']:
        from datetime import timedelta
        new_expires_at = (datetime.now() + timedelta(days=category['expiry_days'])).isoformat()
        db.execute(
            "UPDATE discussion_posts SET expires_at = ? WHERE id = ?",
            (new_expires_at, post_id)
        )
        db.commit()
        flash('Post renewed!', 'success')
    else:
        flash('This post does not expire.', 'error')
    
    db.close()
    return redirect(url_for('view_discussion_post', post_id=post_id))


# ========== Member Discussions Routes ==========

@app.route('/members/discussions')
def member_discussions():
    if not require_member_access():
        return redirect(url_for('login'))
    db = get_db()
    categories = db.execute(
        "SELECT * FROM discussion_categories WHERE section='member' ORDER BY sort_order"
    ).fetchall()
    # For each category, get 3 most recent posts with author name + comment count
    cats_with_posts = []
    for cat in categories:
        posts = db.execute("""
            SELECT dp.*, m.name as author_name,
                   (SELECT COUNT(*) FROM discussion_comments dc WHERE dc.post_id = dp.id AND dc.hidden=0) as comment_count
            FROM discussion_posts dp
            LEFT JOIN members m ON dp.author_id = m.id
            WHERE dp.category_id = ? AND dp.hidden = 0 AND dp.archived = 0
            ORDER BY dp.created_at DESC LIMIT 3
        """, (cat['id'],)).fetchall()
        cats_with_posts.append({'category': dict(cat), 'posts': [dict(p) for p in posts]})
    db.close()
    return render_template('member_discussions.html',
        cats_with_posts=cats_with_posts,
        username=session.get('username', ''),
        role=session.get('role', 'member'))

@app.route('/members/discussions/new', methods=['GET', 'POST'])
def new_member_discussion():
    if not require_member_access():
        return redirect(url_for('login'))
    db = get_db()
    categories = db.execute(
        "SELECT * FROM discussion_categories WHERE section='member' ORDER BY sort_order"
    ).fetchall()
    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        body = request.form.get('body', '').strip()
        category_id = request.form.get('category_id', '').strip()
        if not all([title, body, category_id]):
            flash('Please fill in all fields.', 'error')
            return render_template('member_discussion_new.html', categories=[dict(c) for c in categories], username=session.get('username',''), role=session.get('role','member'))
        if not db.execute("SELECT 1 FROM discussion_categories WHERE id = ? AND section = 'member'", (category_id,)).fetchone():
            db.close()
            abort(404)
        from datetime import datetime
        db.execute(
            "INSERT INTO discussion_posts (category_id, author_id, title, body, created_at) VALUES (?, ?, ?, ?, ?)",
            (category_id, session['user_id'], title, body, datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        )
        db.commit()

        # Determine the right notification category from the slug
        cat_row = db.execute("SELECT slug FROM discussion_categories WHERE id = ?", [category_id]).fetchone()
        slug = cat_row['slug'] if cat_row else ''
        if 'union' in slug:
            notify_cat = 'member_discuss_union'
        elif 'social' in slug or 'off-duty' in slug:
            notify_cat = 'member_discuss_social'
        elif 'question' in slug:
            notify_cat = 'member_discuss_questions'
        else:
            notify_cat = 'member_discuss_general'

        db.close()
        send_push_notification(notify_cat, 'New Discussion', title)
        
        flash('Discussion posted!', 'success')
        return redirect(url_for('member_discussions'))
    db.close()
    return render_template('member_discussion_new.html',
        categories=[dict(c) for c in categories],
        username=session.get('username',''),
        role=session.get('role','member'))

@app.route('/members/discussions/post/<int:post_id>')
def view_member_discussion(post_id):
    if not require_member_access():
        return redirect(url_for('login'))
    db = get_db()
    post = db.execute("""
        SELECT dp.*, m.name as author_name, m.profile_photo as author_photo,
               dc.name as category_name
        FROM discussion_posts dp
        LEFT JOIN members m ON dp.author_id = m.id
        LEFT JOIN discussion_categories dc ON dp.category_id = dc.id
        WHERE dp.id = ? AND dp.hidden = 0
    """, (post_id,)).fetchone()
    if not post:
        db.close()
        flash('Discussion not found.', 'error')
        return redirect(url_for('member_discussions'))
    comments = db.execute("""
        SELECT dc.*, m.name as author_name, m.profile_photo as author_photo
        FROM discussion_comments dc
        LEFT JOIN members m ON dc.author_id = m.id
        WHERE dc.post_id = ? AND dc.hidden = 0
        ORDER BY dc.created_at ASC
    """, (post_id,)).fetchall()
    db.close()
    return render_template('member_discussion_post.html',
        post=dict(post),
        comments=[dict(c) for c in comments],
        username=session.get('username',''),
        role=session.get('role','member'),
        current_user_id=session.get('user_id'))

@app.route('/members/discussions/post/<int:post_id>/comment', methods=['POST'])
def add_member_discussion_comment(post_id):
    if not require_member_access():
        return redirect(url_for('login'))
    body = request.form.get('body', '').strip()
    if not body:
        flash('Comment cannot be empty.', 'error')
        return redirect(url_for('view_member_discussion', post_id=post_id))
    from datetime import datetime
    db = get_db()
    cursor = db.execute(
        "INSERT INTO discussion_comments (post_id, author_id, body, created_at) VALUES (?, ?, ?, ?)",
        (post_id, session['user_id'], body, datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    )
    comment_id = cursor.lastrowid
    db.commit()
    notify_mentions(body, session['user_id'], 'Members Discussion')
    
    # Send notification to post author
    post = db.execute("SELECT author_id, title FROM discussion_posts WHERE id = ?", (post_id,)).fetchone()
    if post and post['author_id'] != session['user_id']:
        commenter = session.get('username', 'Someone')
        send_push_to_user(post['author_id'], '💬 New Reply', f"{commenter} replied to your post: {post['title'][:50]}")
    
    new_comment = get_member_discussion_comment(db, comment_id)
    db.close()

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(success=True, comment=new_comment)

    return redirect(url_for('view_member_discussion', post_id=post_id))

@app.route('/members/discussions/post/<int:post_id>/comments')
def member_discussion_comments(post_id):
    """Return newer member discussion comments for live replies."""
    if not require_member_access():
        return jsonify(success=False, error='Login required'), 401

    after_id = request.args.get('after_id', '0')
    try:
        after_id = int(after_id)
    except ValueError:
        after_id = 0

    db = get_db()
    rows = db.execute("""
        SELECT dc.*, m.name as author_name, m.profile_photo as author_photo, m.id as author_id
        FROM discussion_comments dc
        LEFT JOIN members m ON dc.author_id = m.id
        WHERE dc.post_id = ? AND dc.hidden = 0 AND dc.id > ?
        ORDER BY dc.id ASC
        LIMIT 100
    """, (post_id, after_id)).fetchall()
    comments = [format_discussion_comment(row) for row in rows]
    db.close()
    return jsonify(success=True, comments=comments)


# ========== Background Task: Check Expiring Posts ==========

def check_expiring_posts():
    """
    Check for discussion posts about to expire and send notification emails to authors.
    Runs once per day (simple check on startup, then daily).
    """
    while True:
        try:
            db = get_db()
            
            # Find posts expiring in next 7 days that haven't been notified yet
            seven_days_from_now = (datetime.now() + timedelta(days=7)).isoformat()
            
            expiring_posts = db.execute("""
                SELECT dp.id, dp.title, dp.expires_at, m.email, m.name
                FROM discussion_posts dp
                JOIN members m ON dp.author_id = m.id
                WHERE dp.expires_at IS NOT NULL
                AND dp.expires_at < ?
                AND dp.expires_at > datetime('now')
                AND dp.archived = 0
                AND dp.expiry_notified = 0
            """, (seven_days_from_now,)).fetchall()
            
            for post in expiring_posts:
                # Send email to author
                html_body = f"""
                <html>
                <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
                    <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
                        <h2 style="color: #B91C1C;">Your Post is Expiring Soon</h2>
                        <p>Hello {post['name']},</p>
                        <p>Your post <strong>"{post['title']}"</strong> in the family discussion forum is expiring on <strong>{post['expires_at']}</strong>.</p>
                        <p>If you'd like to keep this post active, you can renew it by visiting the forum.</p>
                        <p>Posts that expire are automatically archived and hidden from view.</p>
                        <p>—<br>Local 3494 Family Portal</p>
                    </div>
                </body>
                </html>
                """
                
                send_email(
                    post['email'],
                    f"Your post '{post['title']}' is expiring soon",
                    html_body
                )
                
                # Mark as notified
                db.execute(
                    "UPDATE discussion_posts SET expiry_notified=1 WHERE id=?",
                    (post['id'],)
                )
                db.commit()
            
            db.close()
        except Exception as e:
            print(f"[ERROR] check_expiring_posts failed: {str(e)}")
        
        # Sleep for 24 hours before next check
        threading.Event().wait(86400)


def start_background_tasks():
    """Start background tasks in separate threads"""
    expiry_thread = threading.Thread(target=check_expiring_posts, daemon=True)
    expiry_thread.start()


def run_migrations():
    """Run database migrations safely at startup"""
    db = get_db()
    
    # Add note column to event_signups if it doesn't exist
    try:
        db.execute("ALTER TABLE event_signups ADD COLUMN note TEXT DEFAULT ''")
        db.commit()
    except Exception:
        # Column already exists, that's fine
        pass
    
    # Create event_declines table if it doesn't exist
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS event_declines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id INTEGER NOT NULL,
                member_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(event_id, member_id)
            )
        """)
        db.commit()
    except Exception:
        # Table already exists, that's fine
        pass

    # Create event_messages table if it doesn't exist
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS event_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id INTEGER NOT NULL,
                member_id INTEGER NOT NULL,
                message TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.commit()
    except Exception:
        # Table already exists, that's fine
        pass
    
    # Create general_meetings table for General Membership Meetings
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS general_meetings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                meeting_date TEXT NOT NULL,
                meeting_time TEXT NOT NULL,
                location TEXT NOT NULL,
                agenda TEXT,
                created_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.commit()
    except Exception:
        # Table already exists, that's fine
        pass
    
    # Create push_tokens table if it doesn't exist
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS push_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token TEXT NOT NULL UNIQUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES members(id)
            )
        """)
        db.commit()
    except Exception:
        pass

    # Create notification_preferences table if it doesn't exist
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS notification_preferences (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                UNIQUE(user_id, category),
                FOREIGN KEY (user_id) REFERENCES members(id)
            )
        """)
        db.commit()
    except Exception:
        pass

    # Create family_community_events table if it doesn't exist
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS family_community_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT,
                event_date TEXT NOT NULL,
                event_time TEXT,
                location TEXT,
                category TEXT DEFAULT 'social',
                created_by_type TEXT NOT NULL,
                created_by_id INTEGER NOT NULL,
                created_by_name TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.commit()
    except Exception:
        pass

    # Create family_event_rsvps table if it doesn't exist
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS family_event_rsvps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id INTEGER NOT NULL,
                user_type TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                user_name TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(event_id, user_type, user_id)
            )
        """)
        db.commit()
    except Exception:
        pass

    # Upgrade legacy community tables explicitly; CREATE IF NOT EXISTS does not add columns.
    community_columns = {row['name'] for row in db.execute('PRAGMA table_info(family_community_events)')}
    for column, definition in (('category', "TEXT DEFAULT 'social'"), ('created_by_type', "TEXT DEFAULT 'family'"), ('created_by_id', 'INTEGER'), ('created_by_name', "TEXT DEFAULT 'Unknown'")):
        if column not in community_columns:
            db.execute(f'ALTER TABLE family_community_events ADD COLUMN {column} {definition}')
    if 'created_by' in community_columns:
        db.execute('UPDATE family_community_events SET created_by_id=created_by WHERE created_by_id IS NULL')
    if 'user_type' in community_columns and 'created_by_type' not in community_columns:
        db.execute("UPDATE family_community_events SET created_by_type=COALESCE(user_type, 'family')")
    rsvp_columns = {row['name'] for row in db.execute('PRAGMA table_info(family_event_rsvps)')}
    if 'user_name' not in rsvp_columns:
        db.execute("ALTER TABLE family_event_rsvps ADD COLUMN user_name TEXT DEFAULT 'Unknown'")
    db.commit()

    # Add section column to discussion_categories if it doesn't exist
    try:
        db.execute("ALTER TABLE discussion_categories ADD COLUMN section TEXT DEFAULT 'family'")
        db.commit()
    except Exception:
        pass  # Column already exists

    # Seed member discussion categories if not already present
    member_cats = db.execute(
        "SELECT COUNT(*) FROM discussion_categories WHERE section='member'"
    ).fetchone()[0]
    if member_cats == 0:
        member_categories = [
            ('General', 'member-general', 'General member discussion', None, 10, 'member'),
            ('Union Business', 'union-business', 'Union news, votes, and official topics', None, 11, 'member'),
            ('Off-Duty & Social', 'off-duty-social', 'Social plans, hobbies, off-duty life', None, 12, 'member'),
            ('Questions', 'member-questions', 'Questions for fellow members', None, 13, 'member'),
        ]
        for name, slug, desc, expiry, order, section in member_categories:
            try:
                db.execute(
                    "INSERT INTO discussion_categories (name, slug, description, expiry_days, sort_order, section) VALUES (?, ?, ?, ?, ?, ?)",
                    (name, slug, desc, expiry, order, section)
                )
            except Exception:
                pass  # Slug conflict, skip
        db.commit()

    # Create member_documents table if it doesn't exist
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS member_documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT,
                url TEXT NOT NULL,
                added_by INTEGER,
                category TEXT NOT NULL DEFAULT 'general',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.commit()
    except Exception:
        pass

    # Organize documents into member-facing sections. Existing rows remain general.
    try:
        db.execute("ALTER TABLE member_documents ADD COLUMN category TEXT NOT NULL DEFAULT 'general'")
        db.commit()
    except Exception:
        db.rollback()  # Column already exists.

    # Seed the first union meeting minutes document exactly once.
    try:
        minutes_url = '/static/documents/union-meeting-minutes/august-25-2026-general-membership-meeting-minutes.pdf'
        db.execute("""
            INSERT INTO member_documents (title, description, url, added_by, category)
            SELECT ?, ?, ?, NULL, 'union_meeting_minutes'
            WHERE NOT EXISTS (SELECT 1 FROM member_documents WHERE url = ?)
        """, (
            'August 25, 2026 General Membership Meeting Minutes',
            'General Membership Meeting minutes from August 25, 2026.',
            minutes_url,
            minutes_url,
        ))
        db.commit()
    except Exception:
        db.rollback()

    # Community-managed useful links. Existing production databases are migrated safely.
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS useful_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                description TEXT,
                added_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (added_by) REFERENCES members(id)
            )
        """)
        db.execute("""
            INSERT INTO useful_links (title, url, description, added_by)
            SELECT ?, ?, ?, NULL
            WHERE NOT EXISTS (SELECT 1 FROM useful_links WHERE url = ?)
        """, ('CAPF Long-Term Disability Plans', 'https://capf.org/long-term-disability-plans/',
              'Information about long-term disability plans from the California Association of Professional Firefighters.',
              'https://capf.org/long-term-disability-plans/'))
        # Approval is no longer part of photo/album publishing. Preserve rejected records.
        db.execute("UPDATE family_photos SET status='approved' WHERE status='pending'")
        db.execute("UPDATE photo_albums SET status='approved' WHERE status='pending'")
        db.execute("UPDATE member_photos SET status='approved' WHERE status='pending'")
        db.execute("UPDATE member_photo_albums SET status='approved' WHERE status='pending'")
        db.commit()
    except Exception:
        db.rollback()

    # Seed initial document if table is empty
    try:
        doc_count = db.execute("SELECT COUNT(*) FROM member_documents").fetchone()[0]
        if doc_count == 0:
            db.execute("""
                INSERT INTO member_documents (title, description, url, added_by)
                VALUES (?, ?, ?, ?)
            """, ('Josh Reese Shift Coverage', 'Shift coverage tracking spreadsheet', 'https://docs.google.com/spreadsheets/d/1YIQnBuG7POQXiBgp2B831KpRV9rREZFzCz8HXS9AB_k/edit?usp=drivesdk', None))
            db.commit()
    except Exception:
        pass

    # Clean up existing bad rows: remove member-only categories from family users
    try:
        db.execute("""
            DELETE FROM notification_preferences
            WHERE category IN ('events','meetings','member_chat','member_discuss_general','member_discuss_union','member_discuss_social','member_discuss_questions')
            AND user_id IN (SELECT id FROM members WHERE role = 'family')
        """)
        db.commit()
    except Exception:
        pass

    # Create notifications table if it doesn't exist
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                category TEXT NOT NULL,
                url TEXT,
                is_read INTEGER DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.commit()
    except Exception:
        pass

    db.close()


# ========== PWA and Push Notifications Routes ==========

@app.route('/firebase-messaging-sw.js')
def firebase_sw():
    """Serve Firebase messaging service worker from root path"""
    return send_from_directory('static', 'firebase-messaging-sw.js', mimetype='application/javascript')


def send_push_notification(category, title, body, exclude_user_id=None):
    """Send push notification to all users with that category enabled."""
    if not _firebase_initialized:
        print(f"[PUSH STUB] Firebase not initialized. Would send: {title}: {body}")
        return
    
    db = get_db()
    try:
        # Define member-only categories
        MEMBER_ONLY_CATEGORIES = {
            'events', 'meetings', 'member_chat',
            'member_discuss_general', 'member_discuss_union',
            'member_discuss_social', 'member_discuss_questions'
        }
        
        # Build query to get tokens for users who have this category enabled
        if category in MEMBER_ONLY_CATEGORIES:
            # Exclude family users from member-only categories
            query = """
                SELECT pt.token, pt.user_id FROM push_tokens pt
                JOIN notification_preferences np ON pt.user_id = np.user_id
                JOIN members m ON pt.user_id = m.id
                WHERE np.category = ? AND np.enabled = 1
                AND m.role != 'family'
            """
        else:
            query = """
                SELECT pt.token, pt.user_id FROM push_tokens pt
                JOIN notification_preferences np ON pt.user_id = np.user_id
                WHERE np.category = ? AND np.enabled = 1
            """
        
        params = [category]
        if exclude_user_id:
            query += " AND pt.user_id != ?"
            params.append(exclude_user_id)
        
        rows = db.execute(query, params).fetchall()
        tokens = [row['token'] for row in rows]
        
        if not tokens:
            return
        
        # Save notifications to DB before sending FCM
        CATEGORY_URLS = {
            'events': '/members/events',
            'meetings': '/members/events',
            'member_chat': '/members/chat',
            'member_discuss_general': '/members/discussions',
            'member_discuss_union': '/members/discussions',
            'member_discuss_social': '/members/discussions',
            'member_discuss_questions': '/members/discussions',
            'family_events': '/family/events',
            'family_community_events': '/family/events',
            'family_chat': '/family/chat',
            'family_discuss': '/family/discussions',
            'family_announcements': '/family/announcements',
        }
        url = CATEGORY_URLS.get(category)
        # Save one notification per user (not per token — users may have multiple devices)
        notified_users = set()
        for row in rows:
            if row['user_id'] not in notified_users:
                save_notification(row['user_id'], title, body, category, url)
                notified_users.add(row['user_id'])
        
        # Send to each token individually (handle invalid tokens)
        invalid_tokens = []
        for token in tokens:
            try:
                message = fcm_messaging.Message(
                    webpush=fcm_messaging.WebpushConfig(
                        data={
                            'title': title,
                            'body': body,
                            'url': url,
                        }
                    ),
                    token=token,
                )
                fcm_messaging.send(message)
            except Exception as e:
                err_str = str(e)
                if 'registration-token-not-registered' in err_str or 'invalid-registration-token' in err_str:
                    invalid_tokens.append(token)
                else:
                    print(f"[PUSH] Error sending to token: {e}")
        
        # Clean up invalid tokens
        if invalid_tokens:
            for token in invalid_tokens:
                db.execute("DELETE FROM push_tokens WHERE token = ?", [token])
            db.commit()
    
    except Exception as e:
        print(f"[PUSH] Error in send_push_notification: {e}")
    
    finally:
        db.close()


def send_push_to_user(user_id, title, body, url=None):
    """Send push notification to a specific user by user_id."""
    if url is None:
        url = '/members/discussions'
    if not _firebase_initialized:
        print(f"[PUSH STUB] Would send to user {user_id}: {title}: {body}")
        return
    db = get_db()
    try:
        tokens = [row['token'] for row in db.execute(
            "SELECT token FROM push_tokens WHERE user_id = ?", (user_id,)
        ).fetchall()]
        if not tokens:
            return
        invalid_tokens = []
        sent = False
        for token in tokens:
            try:
                message = fcm_messaging.Message(
                    webpush=fcm_messaging.WebpushConfig(
                        data={
                            'title': title,
                            'body': body,
                            'url': url,
                        }
                    ),
                    token=token,
                )
                fcm_messaging.send(message)
                sent = True
            except Exception as e:
                if 'INVALID_ARGUMENT' in str(e) or 'NOT_FOUND' in str(e):
                    invalid_tokens.append(token)
        # Save notification once (regardless of how many tokens the user has)
        if sent or tokens:
            save_notification(user_id, title, body, 'direct', url)
        if invalid_tokens:
            for t in invalid_tokens:
                db.execute("DELETE FROM push_tokens WHERE token = ?", (t,))
            db.commit()
    except Exception as e:
        print(f"[PUSH ERROR] send_push_to_user: {e}")
    finally:
        db.close()


def save_notification(user_id, title, body, category, url=None):
    """Save a notification to the DB for display in the bell dropdown."""
    try:
        db = get_db()
        db.execute(
            "INSERT INTO notifications (user_id, title, body, category, url) VALUES (?, ?, ?, ?, ?)",
            (user_id, title, body, category, url)
        )
        db.commit()
        db.close()
    except Exception as e:
        print(f"[NOTIF] Error saving notification: {e}")


def notify_mentions(body, sender_user_id, context_label):
    """Parse @username mentions from body and send targeted push notifications."""
    import re
    mentions = re.findall(r'@(\w+)', body)
    if not mentions:
        return
    db = get_db()
    try:
        for username in set(mentions):  # deduplicate
            user = db.execute(
                "SELECT id FROM members WHERE LOWER(name) = LOWER(?)", (username,)
            ).fetchone()
            if user and user['id'] != sender_user_id:
                send_push_to_user(
                    user['id'],
                    '🔔 You were mentioned',
                    f"Someone mentioned you in {context_label}"
                )
    except Exception as e:
        print(f"[PUSH ERROR] notify_mentions: {e}")
    finally:
        db.close()


@app.route('/api/push/register', methods=['POST'])
def register_push_token():
    """Register a device token for push notifications"""
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Not logged in'}), 401
    
    data = request.get_json()
    token = data.get('token', '').strip()
    
    if not token:
        return jsonify({'success': False, 'error': 'Token required'}), 400
    
    try:
        db = get_db()
        
        # Check if token already exists for this user
        existing = db.execute(
            "SELECT id FROM push_tokens WHERE user_id = ? AND token = ?",
            (session['user_id'], token)
        ).fetchone()
        
        if not existing:
            # Delete old tokens from the same FCM instance (same device/browser)
            instance_id = token.split(':')[0] if ':' in token else token[:20]
            db.execute(
                "DELETE FROM push_tokens WHERE user_id = ? AND token LIKE ?",
                (session['user_id'], instance_id + '%')
            )
            # Insert new token
            db.execute(
                "INSERT INTO push_tokens (user_id, token) VALUES (?, ?)",
                (session['user_id'], token)
            )
            # Seed notification preferences based on user role
            # Look up user's role from members table
            user = db.execute(
                "SELECT role FROM members WHERE id = ?",
                (session['user_id'],)
            ).fetchone()
            
            # Determine which categories to seed based on role
            if user and user['role'] == 'family':
                # Family users only get family categories
                default_categories = [
                    'family_events', 'family_community_events', 'family_chat', 'family_discuss', 'family_announcements'
                ]
            else:
                # Members (and other roles) get all categories
                default_categories = [
                    'events', 'meetings', 'member_chat',
                    'member_discuss_general', 'member_discuss_union', 'member_discuss_social', 'member_discuss_questions',
                    'family_events', 'family_community_events', 'family_chat', 'family_discuss', 'family_announcements'
                ]
            
            for cat in default_categories:
                exists = db.execute(
                    "SELECT id FROM notification_preferences WHERE user_id = ? AND category = ?",
                    (session['user_id'], cat)
                ).fetchone()
                if not exists:
                    db.execute(
                        "INSERT INTO notification_preferences (user_id, category, enabled) VALUES (?, ?, 1)",
                        (session['user_id'], cat)
                    )
            db.commit()
        
        db.close()
        return jsonify({'success': True})
    except Exception as e:
        print(f"[ERROR] Failed to register push token: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/notifications')
def get_notifications():
    """Get last 5 notifications + unread count for current user."""
    if 'user_id' not in session:
        return jsonify({'success': False}), 401
    db = get_db()
    notifs = db.execute(
        "SELECT id, title, body, category, url, is_read, created_at FROM notifications WHERE user_id = ? ORDER BY created_at DESC LIMIT 5",
        (session['user_id'],)
    ).fetchall()
    unread = db.execute(
        "SELECT COUNT(*) as cnt FROM notifications WHERE user_id = ? AND is_read = 0",
        (session['user_id'],)
    ).fetchone()['cnt']
    db.close()
    return jsonify({
        'success': True,
        'notifications': [dict(n) for n in notifs],
        'unread_count': unread
    })


@app.route('/api/notifications/mark-read', methods=['POST'])
def mark_notifications_read():
    """Mark all notifications as read for current user."""
    if 'user_id' not in session:
        return jsonify({'success': False}), 401
    db = get_db()
    db.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (session['user_id'],))
    db.commit()
    db.close()
    return jsonify({'success': True})


@app.route('/api/notifications/<int:notif_id>/read', methods=['POST'])
def mark_notification_read(notif_id):
    """Mark a single notification as read for current user."""
    if 'user_id' not in session:
        return jsonify({'success': False}), 401
    db = get_db()
    db.execute("UPDATE notifications SET is_read = 1 WHERE id = ? AND user_id = ?", (notif_id, session['user_id'],))
    db.commit()
    db.close()
    return jsonify({'success': True})


@app.route('/api/push/preferences', methods=['GET', 'POST'])
def push_preferences():
    """Get or update notification preferences"""
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Not logged in'}), 401
    
    db = get_db()
    
    if request.method == 'GET':
        # Return current preferences
        prefs = db.execute(
            "SELECT category, enabled FROM notification_preferences WHERE user_id = ?",
            (session['user_id'],)
        ).fetchall()
        db.close()
        
        prefs_dict = {p['category']: bool(p['enabled']) for p in prefs}
        return jsonify({'success': True, 'preferences': prefs_dict})
    
    elif request.method == 'POST':
        # Update preferences
        data = request.get_json()
        
        # Get all notification categories
        categories = [
            'events', 'meetings', 'member_chat',
            'member_discuss_general', 'member_discuss_union', 'member_discuss_social', 'member_discuss_questions',
            'family_events', 'family_chat', 'family_discuss', 'family_announcements',
            'family_community_events'
        ]
        
        try:
            for category in categories:
                enabled = data.get(category, True)
                
                # Check if preference exists
                existing = db.execute(
                    "SELECT id FROM notification_preferences WHERE user_id = ? AND category = ?",
                    (session['user_id'], category)
                ).fetchone()
                
                if existing:
                    # Update existing
                    db.execute(
                        "UPDATE notification_preferences SET enabled = ? WHERE user_id = ? AND category = ?",
                        (1 if enabled else 0, session['user_id'], category)
                    )
                else:
                    # Insert new
                    db.execute(
                        "INSERT INTO notification_preferences (user_id, category, enabled) VALUES (?, ?, ?)",
                        (session['user_id'], category, 1 if enabled else 0)
                    )
            
            db.commit()
            db.close()
            return jsonify({'success': True})
        except Exception as e:
            db.close()
            print(f"[ERROR] Failed to update preferences: {str(e)}")
            return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/members/get-the-app')
def member_get_app():
    """Member PWA install page"""
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    db = get_db()
    
    # Get user's current notification preferences
    prefs = db.execute(
        "SELECT category, enabled FROM notification_preferences WHERE user_id = ?",
        (session['user_id'],)
    ).fetchall()
    db.close()
    
    # Convert to dict with defaults
    preferences = {
        'events': True,
        'meetings': True,
        'member_chat': True,
        'member_discuss_general': True,
        'member_discuss_union': True,
        'member_discuss_social': True,
        'member_discuss_questions': True,
        'family_events': True,
        'family_community_events': True,
        'family_chat': True,
        'family_discuss': True,
        'family_announcements': True
    }
    
    for pref in prefs:
        preferences[pref['category']] = bool(pref['enabled'])
    
    return render_template('member_get_app.html',
        username=session.get('username', ''),
        role=session.get('role', 'member'),
        preferences=preferences)


@app.route('/family/get-the-app')
def family_get_app():
    """Family PWA install page"""
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    db = get_db()
    
    # Get user's current notification preferences
    prefs = db.execute(
        "SELECT category, enabled FROM notification_preferences WHERE user_id = ?",
        (session['user_id'],)
    ).fetchall()
    db.close()
    
    # Convert to dict with defaults
    preferences = {
        'family_events': True,
        'family_community_events': True,
        'family_chat': True,
        'family_discuss': True,
        'family_announcements': True
    }
    
    for pref in prefs:
        if pref['category'] in preferences:
            preferences[pref['category']] = bool(pref['enabled'])
    
    return render_template('family_get_app.html',
        username=session.get('username', ''),
        role=session.get('role', 'member'),
        preferences=preferences)


# Run migrations at module level so they execute on WSGI import (PythonAnywhere).
# NOTE: init_db() is NOT here — too slow (seeding). New tables go in run_migrations() instead.
# NOTE: start_background_tasks() is NOT here — WSGI may import app multiple times, causing duplicate threads.
run_migrations()

if __name__ == '__main__':
    update_agent_status('union-website-skeleton', 'done', 'Union website skeleton built successfully')
    print("Union Website starting on http://localhost:5002")
    app.run(host='0.0.0.0', port=5002, debug=False)
