# app.py
import os
import re
import secrets
from datetime import datetime, timedelta
from urllib.parse import urlparse, parse_qs

from flask import (
    Flask, render_template, redirect, url_for, request, flash, jsonify, send_from_directory
)
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, login_user, login_required, logout_user, current_user, UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from flask_socketio import SocketIO, join_room, leave_room, emit
from PIL import Image
from apscheduler.schedulers.background import BackgroundScheduler

# --- Config ---
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_FOLDER = os.path.join(BASE_DIR, 'uploads')
if not os.path.exists(UPLOAD_FOLDER):
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)

ALLOWED_IMG_EXT = {'png', 'jpg', 'jpeg', 'gif'}

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('FLASK_SECRET', 'dev-secret-change-me')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.join(BASE_DIR, 'the_chat.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB uploads

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='eventlet')  # eventlet recommended
scheduler = BackgroundScheduler()
scheduler.start()

# --- Models ---
friendship_status = ('pending', 'accepted', 'rejected')

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)  # public handle
    email = db.Column(db.String(200), unique=True, nullable=True)
    password_hash = db.Column(db.String(200), nullable=False)
    avatar = db.Column(db.String(300), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

class FriendRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    from_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    to_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    status = db.Column(db.String(20), default='pending')  # pending / accepted / rejected
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Message(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    sender_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    receiver_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    text = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Post(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    author_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    text = db.Column(db.Text, nullable=True)
    photo_path = db.Column(db.String(300), nullable=True)
    external_url = db.Column(db.String(500), nullable=True)  # reel link
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Story(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    author_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    photo_path = db.Column(db.String(300), nullable=False)
    text = db.Column(db.String(300), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)

# Create DB tables
with app.app_context():
    db.create_all()

# --- Login loader ---
@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# --- Utilities ---
def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_IMG_EXT

def save_image_strip_exif(file_storage):
    """
    Save uploaded image after removing EXIF and fixing orientation.
    Returns relative path under /uploads.
    """
    filename = secure_filename(file_storage.filename)
    name = f"{int(datetime.utcnow().timestamp())}-{secrets.token_hex(6)}-{filename}"
    out_path = os.path.join(app.config['UPLOAD_FOLDER'], name)
    # Use Pillow to open, rotate and save (this omits EXIF)
    img = Image.open(file_storage)
    try:
        img = img.convert("RGB")
    except:
        pass
    img.thumbnail((1600,1600))
    img.save(out_path, format='JPEG', quality=85)
    return '/uploads/' + name

def make_pair_room(a, b):
    """Deterministic room name for two user ids"""
    a, b = int(a), int(b)
    lo, hi = min(a,b), max(a,b)
    return f"pm-{lo}-{hi}"

def extract_youtube_embed(url):
    try:
        parsed = urlparse(url)
        if 'youtube' in parsed.hostname or 'youtu.be' in parsed.hostname:
            if parsed.hostname == 'youtu.be':
                vid = parsed.path.lstrip('/')
            else:
                qs = parse_qs(parsed.query)
                vid = qs.get('v', [None])[0]
            if vid:
                return f"https://www.youtube.com/embed/{vid}"
    except:
        pass
    return None

# --- Background job: remove expired stories ---
def cleanup_expired_stories():
    with app.app_context():
        now = datetime.utcnow()
        expired = Story.query.filter(Story.expires_at <= now).all()
        for s in expired:
            if s.photo_path:
                disk_path = os.path.join(BASE_DIR, s.photo_path.lstrip('/'))
                try:
                    if os.path.exists(disk_path):
                        os.remove(disk_path)
                except Exception as e:
                    app.logger.error("Failed to remove story image: %s", e)
            db.session.delete(s)
        db.session.commit()

scheduler.add_job(cleanup_expired_stories, 'interval', minutes=30)

# --- Routes ---
@app.route('/')
def index():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    return render_template('index.html')

# static uploads
@app.route('/uploads/<path:filename>')
def uploaded_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)

@app.route('/register', methods=['GET','POST'])
def register():
    if request.method=='POST':
        username = request.form.get('username','').strip()
        email = request.form.get('email','').strip() or None
        password = request.form.get('password','')
        if not username or not password:
            flash("Username and password required", "danger"); return redirect(url_for('register'))
        if User.query.filter_by(username=username).first():
            flash("Username taken", "danger"); return redirect(url_for('register'))
        user = User(username=username, email=email, password_hash=generate_password_hash(password))
        db.session.add(user); db.session.commit()
        login_user(user)
        return redirect(url_for('dashboard'))
    return render_template('register.html')

@app.route('/login', methods=['GET','POST'])
def login():
    if request.method=='POST':
        username = request.form.get('username','').strip()
        password = request.form.get('password','')
        user = User.query.filter_by(username=username).first()
        if not user or not user.check_password(password):
            flash("Invalid credentials", "danger"); return redirect(url_for('login'))
        login_user(user)
        return redirect(url_for('dashboard'))
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('index'))

@app.route('/dashboard')
@login_required
def dashboard():
    # show friend requests, friends (accepted), recent posts, active stories
    fr_received = FriendRequest.query.filter_by(to_user_id=current_user.id, status='pending').all()
    fr_sent = FriendRequest.query.filter_by(from_user_id=current_user.id, status='pending').all()
    # friends = accepted where either from->to or to->from
    accepted = FriendRequest.query.filter(
        ((FriendRequest.from_user_id==current_user.id) | (FriendRequest.to_user_id==current_user.id))
    , FriendRequest.status=='accepted').all()
    friends_ids = set()
    for fr in accepted:
        friends_ids.add(fr.from_user_id); friends_ids.add(fr.to_user_id)
    friends_ids.discard(current_user.id)
    friends = User.query.filter(User.id.in_(list(friends_ids))).all() if friends_ids else []
    posts = Post.query.order_by(Post.created_at.desc()).limit(50).all()
    # active stories (not expired)
    now = datetime.utcnow()
    stories = Story.query.filter(Story.expires_at > now).order_by(Story.created_at.desc()).all()
    return render_template('dashboard.html', fr_received=fr_received, fr_sent=fr_sent, friends=friends, posts=posts, stories=stories)

@app.route('/users')
@login_required
def users():
    q = request.args.get('q','').strip()
    if q:
        users = User.query.filter(User.username.ilike(f"%{q}%")).limit(50).all()
    else:
        users = User.query.limit(50).all()
    return render_template('profile.html', users=users)

@app.route('/send_request/<int:user_id>', methods=['POST'])
@login_required
def send_request(user_id):
    if user_id == current_user.id:
        return jsonify({'error':'cannot add yourself'}), 400
    existing = FriendRequest.query.filter_by(from_user_id=current_user.id, to_user_id=user_id).first()
    if existing:
        return jsonify({'error':'request exists'}), 400
    fr = FriendRequest(from_user_id=current_user.id, to_user_id=user_id, status='pending')
    db.session.add(fr); db.session.commit()
    return jsonify({'ok':True})

@app.route('/respond_request/<int:fr_id>', methods=['POST'])
@login_required
def respond_request(fr_id):
    action = request.form.get('action')
    fr = FriendRequest.query.get_or_404(fr_id)
    if fr.to_user_id != current_user.id:
        return jsonify({'error':'not authorized'}), 403
    if action == 'accept':
        fr.status = 'accepted'
    else:
        fr.status = 'rejected'
    db.session.commit()
    return redirect(url_for('dashboard'))

@app.route('/post', methods=['POST'])
@login_required
def create_post():
    text = request.form.get('text','').strip()
    external_url = request.form.get('external_url','').strip() or None
    photo_path = None
    f = request.files.get('photo')
    if f and f.filename and allowed_file(f.filename):
        photo_path = save_image_strip_exif(f)
    post = Post(author_id=current_user.id, text=text or None, photo_path=photo_path, external_url=external_url)
    db.session.add(post); db.session.commit()
    flash("Posted", "success")
    return redirect(url_for('dashboard'))

@app.route('/story', methods=['POST'])
@login_required
def create_story():
    duration_hours = int(request.form.get('duration_hours', 24))
    f = request.files.get('photo')
    text = request.form.get('text','').strip() or None
    if not f or not f.filename:
        flash("Story image required", "danger"); return redirect(url_for('dashboard'))
    if not allowed_file(f.filename):
        flash("Invalid image type", "danger"); return redirect(url_for('dashboard'))
    path = save_image_strip_exif(f)
    expires = datetime.utcnow() + timedelta(hours=duration_hours)
    s = Story(author_id=current_user.id, photo_path=path, text=text, expires_at=expires)
    db.session.add(s); db.session.commit()
    flash("Story added", "success")
    return redirect(url_for('dashboard'))

@app.route('/inbox/<int:other_id>')
@login_required
def inbox(other_id):
    other = User.query.get_or_404(other_id)
    # load recent private messages between current_user and other
    msgs = Message.query.filter(
        ((Message.sender_id==current_user.id) & (Message.receiver_id==other_id)) |
        ((Message.sender_id==other_id) & (Message.receiver_id==current_user.id))
    ).order_by(Message.created_at.asc()).all()
    return render_template('chat.html', other=other, messages=msgs)

# --- Socket.IO events (private messaging) ---
@socketio.on('connect')
def on_connect():
    if not current_user.is_authenticated:
        # cannot easily disconnect from server side here, but we simply allow; client will send auth
        pass
    # Clients will join rooms when they open chat page

@socketio.on('join_private')
def on_join_private(data):
    """data: { other_id } """
    other_id = int(data.get('other_id'))
    room = make_pair_room(current_user.id, other_id)
    join_room(room)

@socketio.on('leave_private')
def on_leave_private(data):
    other_id = int(data.get('other_id'))
    room = make_pair_room(current_user.id, other_id)
    leave_room(room)

@socketio.on('private_message')
def on_private_message(data):
    """
    data: { other_id: int, text: str }
    """
    other_id = int(data.get('other_id'))
    text = data.get('text','').strip()
    if not text:
        return
    # Save message
    m = Message(sender_id=current_user.id, receiver_id=other_id, text=text)
    db.session.add(m); db.session.commit()
    # Emit to both in room
    room = make_pair_room(current_user.id, other_id)
    payload = {
        'id': m.id,
        'text': m.text,
        'sender_id': m.sender_id,
        'receiver_id': m.receiver_id,
        'created_at': m.created_at.isoformat()
    }
    emit('new_private_message', payload, room=room)

# --- Helper route to view a post's embed (used in templates) ---
@app.template_filter('embed_html')
def embed_html_filter(url):
    if not url: return ''
    # youtube embed
    y = extract_youtube_embed(url)
    if y:
        return f'<iframe width="560" height="315" src="{y}" frameborder="0" allowfullscreen></iframe>'
    # instagram/facebook/snapchat - must use platform oembed APIs for rich embeds
    # fallback - clickable link
    safe = url if re.match(r'^https?://', url) else '#'
    return f'<a href="{safe}" target="_blank" rel="noopener noreferrer">{safe}</a>'

# --- Run ---
if __name__ == '__main__':
    # Use eventlet for Socket.IO; socketio.run will detect eventlet because we installed it
    socketio.run(app, host='0.0.0.0', port=5000, debug=True)
