from __future__ import annotations
from datetime import datetime, date, time as dtime, timedelta
from pathlib import Path
import os, io, csv, json, smtplib
from email.message import EmailMessage

from flask import Flask, render_template, request, redirect, url_for, abort, send_from_directory
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, login_user, logout_user, login_required, current_user, UserMixin
from werkzeug.security import generate_password_hash, check_password_hash

# ----------------------------
# 基础配置
# ----------------------------
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "app.db"
app = Flask(__name__, template_folder=str(BASE_DIR/"templates"), static_folder=str(BASE_DIR/"static"))
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY", "dev-key"),
    SQLALCHEMY_DATABASE_URI=f"sqlite:///{DB_PATH}",
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
)

# 可选通知配置（邮件 / 短信 / 控制台）
NOTIFY_PROVIDER = os.environ.get("NOTIFY_PROVIDER", "console").lower()  # console | email | sms
SMTP_HOST = os.environ.get("SMTP_HOST")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER")
SMTP_PASS = os.environ.get("SMTP_PASS")
MAIL_SENDER = os.environ.get("MAIL_SENDER", SMTP_USER or "noreply@example.com")
MAIL_TO     = os.environ.get("MAIL_TO")  # 没有用户邮箱时的兜底
TWILIO_SID = os.environ.get("TWILIO_ACCOUNT_SID")
TWILIO_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN")
TWILIO_FROM = os.environ.get("TWILIO_FROM")
SMS_TO      = os.environ.get("SMS_TO")  # 没有用户手机号时的兜底

# ----------------------------
# 初始化
# ----------------------------
login_manager = LoginManager(app)
login_manager.login_view = "login"
db = SQLAlchemy(app)

# ----------------------------
# 数据模型
# ----------------------------
class Audit(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, index=True)
    action = db.Column(db.String(50), nullable=False)  # create/update/delete/restore/send/login/logout
    entity = db.Column(db.String(50))                 # reminder/drug/user
    entity_id = db.Column(db.Integer)
    details = db.Column(db.Text)                      # JSON 字符串
    ip = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False, default=generate_password_hash("admin123"))
    role = db.Column(db.String(20), default="user")  # user / admin
    email = db.Column(db.String(120))
    phone = db.Column(db.String(30))
    created_at = db.Column(db.DateTime, default=datetime.now)

    reminders = db.relationship("Reminder", back_populates="user")
    drugs = db.relationship("Drug", back_populates="user")

class Drug(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    dose = db.Column(db.String(40))
    unit = db.Column(db.String(20))
    frequency = db.Column(db.String(40))
    note = db.Column(db.String(255))
    start_date = db.Column(db.Date)
    end_date = db.Column(db.Date)
    deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime)

    user_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    user = db.relationship("User", back_populates="drugs")

    created_at = db.Column(db.DateTime, default=datetime.now)

class Reminder(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    at = db.Column(db.DateTime, index=True, nullable=False)
    channel = db.Column(db.String(10), default="app")    # app/sms/email
    status = db.Column(db.String(10), default="pending") # pending/sent/overdue
    note = db.Column(db.String(255))
    deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime)

    user_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    user = db.relationship("User", back_populates="reminders")

    drug_id = db.Column(db.Integer, db.ForeignKey("drug.id"))
    drug = db.relationship("Drug")

    created_at = db.Column(db.DateTime, default=datetime.now)

# ----------------------------
# 登录
# ----------------------------
@login_manager.user_loader
def load_user(user_id: str):
    try:
        return User.query.get(int(user_id))
    except Exception:
        return None

# ----------------------------
# 小工具
# ----------------------------
@app.template_filter("datetimeformat")
def datetimeformat(v: datetime, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return v.strftime(fmt) if v else ""

def log_audit(action: str, entity: str|None=None, entity_id: int|None=None, details: dict|None=None):
    a = Audit(user_id=(current_user.id if getattr(current_user, 'is_authenticated', False) else None),
              action=action, entity=entity, entity_id=entity_id,
              details=(json.dumps(details, ensure_ascii=False) if details else None),
              ip=request.remote_addr)
    db.session.add(a)

from datetime import time as dtime_cls
import re, unicodedata

def parse_times_csv(csv_text: str) -> list[dtime]:
    items: list[dtime] = []
    if not csv_text:
        return items
    s = unicodedata.normalize('NFKC', str(csv_text))
    s = s.replace('；', ',').replace('，', ',').replace('、', ',').replace(';', ',')
    for token in re.split(r'[\,\s]+', s):
        t = token.strip()
        if not t: continue
        t = t.replace('：', ':').replace('点', ':').replace('.', ':')
        parts = t.split(':')
        hh = int(parts[0]) if parts and parts[0] else 0
        mm = int(parts[1]) if len(parts)>1 and parts[1] else 0
        if 0<=hh<=23 and 0<=mm<=59:
            items.append(dtime(hh, mm))
    return items

# ----------------------------
# 权限
# ----------------------------
from functools import wraps

def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role != 'admin':
            abort(403)
        return fn(*args, **kwargs)
    return wrapper

# ----------------------------
# 通知适配层
# ----------------------------
class Notifier:
    def send(self, to: str, subject: str, body: str):
        if NOTIFY_PROVIDER == 'email':
            if not SMTP_HOST or not SMTP_USER or not SMTP_PASS:
                print('[EMAIL] 配置缺失，降级为控制台输出')
                print(subject, body); return
            msg = EmailMessage()
            msg['From'] = MAIL_SENDER
            msg['To'] = to or MAIL_TO
            msg['Subject'] = subject
            msg.set_content(body)
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as s:
                s.starttls()
                s.login(SMTP_USER, SMTP_PASS)
                s.send_message(msg)
        elif NOTIFY_PROVIDER == 'sms':
            try:
                from twilio.rest import Client
            except Exception:
                print('[SMS] 未安装 twilio 或导入失败，降级为控制台输出')
                print(subject, body); return
            if not (TWILIO_SID and TWILIO_TOKEN and TWILIO_FROM):
                print('[SMS] 配置缺失，降级为控制台输出')
                print(subject, body); return
            client = Client(TWILIO_SID, TWILIO_TOKEN)
            client.messages.create(to=to or SMS_TO, from_=TWILIO_FROM, body=body)
        else:
            print('[CONSOLE]', subject, body)

notifier = Notifier()

# ----------------------------
# 视图 / 路由
# ----------------------------
@app.route('/login', methods=['GET','POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username','').strip()
        password = request.form.get('password','')
        user = User.query.filter_by(name=username).first()
        if user and check_password_hash(user.password_hash, password):
            login_user(user)
            log_audit('login', 'user', user.id)
            db.session.commit()
            return redirect(request.args.get('next') or url_for('index'))
        return render_template('login.html', error='用户名或密码错误')
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    log_audit('logout', 'user', current_user.id)
    logout_user()
    db.session.commit()
    return redirect(url_for('login'))

@app.route('/')
@login_required
def index():
    # 过滤
    q_from = request.args.get('from'); q_to = request.args.get('to')
    q_user = request.args.get('user'); q_status = request.args.get('status')
    sort = request.args.get('sort','time'); order = request.args.get('order','asc')
    page = max(1, int(request.args.get('page', 1)))
    per_page = min(100, max(10, int(request.args.get('per_page', 10))))

    query = Reminder.query.join(User).join(Drug).filter(Reminder.deleted==False, Drug.deleted==False)  # noqa: E712

    if q_from:
        dt_from = datetime.fromisoformat(q_from)
        query = query.filter(Reminder.at >= dt_from)
    if q_to:
        dt_to = datetime.fromisoformat(q_to) + timedelta(days=1)
        query = query.filter(Reminder.at < dt_to)
    if q_user:
        query = query.filter(User.name.contains(q_user))
    if q_status:
        query = query.filter(Reminder.status==q_status)

    sort_map = {
        'time': Reminder.at,
        'user': User.name,
        'freq': Drug.frequency,
        'channel': Reminder.channel,
    }
    col = sort_map.get(sort, Reminder.at)
    query = query.order_by(col.asc() if order=='asc' else col.desc())

    total = query.count()
    rows = query.offset((page-1)*per_page).limit(per_page).all()
    pages = max(1, (total+per_page-1)//per_page)

    today0 = datetime.combine(date.today(), dtime.min)
    today1 = today0 + timedelta(days=1)

    ctx = {
        'users_count': User.query.count(),
        'new_users_today': User.query.filter(User.created_at >= today0).count(),
        'reminders_today': Reminder.query.filter(Reminder.at >= today0, Reminder.at < today1, Reminder.deleted==False).count(),
        'sent_today': Reminder.query.filter(Reminder.at >= today0, Reminder.at < today1, Reminder.status=='sent', Reminder.deleted==False).count(),
        'pending_today': Reminder.query.filter(Reminder.at >= today0, Reminder.at < today1, Reminder.status=='pending', Reminder.deleted==False).count(),
        'active_drugs': Drug.query.filter(((Drug.end_date==None) | (Drug.end_date>=date.today())) & (Drug.deleted==False)).count(),  # noqa: E711
        'new_drugs_week': Drug.query.filter(Drug.created_at >= (datetime.now() - timedelta(days=7)), Drug.deleted==False).count(),
        'page': page, 'pages': pages, 'total': total,
        'sort': sort, 'order': order, 'per_page': per_page,
        'reminders': [
            {
                'id': r.id,
                'time': r.at,
                'user_name': r.user.name if r.user else '',
                'drug_name': r.drug.name if r.drug else '',
                'dose': r.drug.dose if r.drug else '',
                'unit': r.drug.unit if r.drug else '',
                'frequency': r.drug.frequency if r.drug else '',
                'channel': r.channel,
                'note': r.note or (r.drug.note if r.drug else None),
            } for r in rows
        ],
    }
    return render_template('index.html', **ctx)

@app.route('/drugs/new', methods=['POST'])
@login_required
def create_drug():
    user_name = request.form.get('user_name','').strip() or '默认用户'
    user = User.query.filter_by(name=user_name).first()
    if not user:
        user = User(name=user_name, password_hash=generate_password_hash(os.urandom(8).hex()))
        db.session.add(user); db.session.flush()

    name = request.form.get('drug_name','').strip()
    dose = request.form.get('dose','').strip()
    unit = request.form.get('unit','').strip()
    frequency = request.form.get('frequency','').strip()
    times_csv = request.form.get('times','').strip()
    start_date_str = request.form.get('start_date')
    end_date_str = request.form.get('end_date')
    channel = request.form.get('channel','app')
    note = request.form.get('note')

    if not name:
        return redirect(url_for('index'))

    d = Drug(name=name, dose=dose, unit=unit, frequency=frequency, note=note, user=user,
             start_date=(datetime.fromisoformat(start_date_str).date() if start_date_str else None),
             end_date=(datetime.fromisoformat(end_date_str).date() if end_date_str else None))
    db.session.add(d); db.session.flush()
    log_audit('create', 'drug', d.id, {'name': name})

    times = parse_times_csv(times_csv) or [dtime(8,0), dtime(20,0)]
    begin = d.start_date or date.today()
    end = d.end_date or (date.today()+timedelta(days=6))
    day = begin
    while day <= end:
        for t in times:
            at_dt = datetime.combine(day, t)
            r = Reminder(at=at_dt, channel=channel, note=note, user=user, drug=d, status='pending')
            db.session.add(r)
        day += timedelta(days=1)
    db.session.commit()
    return redirect(url_for('index'))

@app.route('/reminders/bulk', methods=['POST'])
@login_required
def reminders_bulk():
    action = request.form.get('action')
    ids = [int(i) for i in request.form.get('ids','').split(',') if i.isdigit()]
    if not ids: return redirect(url_for('index'))

    q = Reminder.query.filter(Reminder.id.in_(ids))
    if action == 'delete':
        now = datetime.now()
        for r in q.all():
            r.deleted = True; r.deleted_at = now
            log_audit('delete', 'reminder', r.id)
    elif action == 'restore':
        for r in q.all():
            r.deleted = False; r.deleted_at = None
            log_audit('restore', 'reminder', r.id)
    elif action == 'mark_sent':
        for r in q.all():
            r.status = 'sent'
            # 发送真实通知（若配置了）
            to_mail = (r.user.email if r.user and r.user.email else MAIL_TO)
            to_sms  = (r.user.phone if r.user and r.user.phone else SMS_TO)
            subject = f"用药提醒：{r.drug.name if r.drug else ''}"
            body = f"请在 {r.at.strftime('%Y-%m-%d %H:%M')} 服用 {r.drug.name if r.drug else ''} {r.drug.dose or ''}{r.drug.unit or ''}"
            if NOTIFY_PROVIDER == 'email':
                notifier.send(to_mail, subject, body)
            elif NOTIFY_PROVIDER == 'sms':
                notifier.send(to_sms, subject, body)
            else:
                notifier.send('-', subject, body)
            log_audit('send', 'reminder', r.id, {'provider': NOTIFY_PROVIDER})
    elif action == 'mark_pending':
        q.update({Reminder.status: 'pending'})
        for rid in ids:
            log_audit('update', 'reminder', rid, {'status': 'pending'})
    db.session.commit()
    return redirect(url_for('index'))

@app.route('/admin/audits')
@login_required
@admin_required
def audits_page():
    page = max(1, int(request.args.get('page', 1)))
    per_page = min(100, max(20, int(request.args.get('per_page', 20))))
    q = Audit.query.order_by(Audit.id.desc())
    total = q.count()
    rows = q.offset((page-1)*per_page).limit(per_page).all()
    return render_template('audits.html', rows=rows, page=page, pages=max(1,(total+per_page-1)//per_page), total=total)

@app.route('/import', methods=['GET','POST'], endpoint='import_csv')
@login_required
def import_csv():
    if request.method == 'GET':
        return render_template('import.html')
    f = request.files.get('file')
    if not f: return redirect(url_for('import_csv'))
    content = f.read().decode('utf-8-sig')
    reader = csv.DictReader(io.StringIO(content))
    created = 0
    for row in reader:
        uname = (row.get('user_name') or '默认用户').strip()
        user = User.query.filter_by(name=uname).first()
        if not user:
            user = User(name=uname, password_hash=generate_password_hash(os.urandom(8).hex()))
            db.session.add(user); db.session.flush()
        d = Drug(
            name=(row.get('drug_name') or '').strip(),
            dose=(row.get('dose') or '').strip(),
            unit=(row.get('unit') or '').strip(),
            frequency=(row.get('frequency') or '').strip(),
            note=(row.get('note') or '').strip() or None,
            user=user,
            start_date=(datetime.fromisoformat(row.get('start_date')).date() if row.get('start_date') else None),
            end_date=(datetime.fromisoformat(row.get('end_date')).date() if row.get('end_date') else None),
        )
        db.session.add(d); db.session.flush()
        times = parse_times_csv(row.get('times','')) or [dtime(8,0), dtime(20,0)]
        begin = d.start_date or date.today()
        end = d.end_date or begin
        day = begin
        while day <= end:
            for t in times:
                db.session.add(Reminder(at=datetime.combine(day,t), channel=(row.get('channel') or 'app'), note=d.note, user=user, drug=d, status='pending'))
                created += 1
            day += timedelta(days=1)
    db.session.commit()
    log_audit('import', 'drug', None, {'created': created})
    db.session.commit()
    return redirect(url_for('index'))

@app.route('/static/<path:filename>')
def static_files(filename):
    return send_from_directory(app.static_folder, filename)

# ----------------------------
# 启动 & 首次初始化
# ----------------------------
if __name__ == '__main__':
    (BASE_DIR/"templates").mkdir(exist_ok=True)
    (BASE_DIR/"static").mkdir(exist_ok=True)
    with app.app_context():
        db.create_all()
        # 如果没有任何用户，创建一个默认管理员（请登录后尽快修改密码）
        if not User.query.first():
            admin = User(name='admin', role='admin', password_hash=generate_password_hash('admin123'))
            db.session.add(admin); db.session.commit()
            print('\n[INIT] 已创建默认管理员账户：admin / admin123 （仅用于本地开发，请尽快修改！）\n')
    app.run(debug=True)
