from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session, send_from_directory, send_file, make_response
import resend
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user

import firebase_admin
from firebase_admin import credentials, db, auth, firestore, storage
from config import Config
import json
from datetime import datetime, timedelta
from functools import wraps
from werkzeug.utils import secure_filename
import os
import base64
import logging
from xml.etree import ElementTree as ET
from dotenv import load_dotenv

# Set up logging
logger = logging.getLogger(__name__)
from models.email_service import EmailService
from models.email_templates import get_system_email_catalog
import pytz
from google.cloud import storage as gcs_storage

from PIL import Image, ImageDraw, ImageFont
from io import BytesIO
from utils import register_filters, get_conference_by_code
# Temporarily commented out to use app.py /registration route instead of blueprint route
# from routes.user_routes import user_routes
import io
import mimetypes
import uuid
from services.yoco_service import create_payment_session, verify_payment, process_payment_webhook, get_yoco_payments

try:
    from dotenv import load_dotenv
except ImportError:
    print("Warning: python-dotenv not installed. Please install it using: pip install python-dotenv")
    def load_dotenv(): pass

load_dotenv()  # Add this before creating the Flask app

# Load environment variables
load_dotenv()

# Initialize Flask app
app = Flask(__name__)

# Load configuration from Config class
app.config.from_object(Config)

# Configure WhiteNoise for static file serving in production
if os.environ.get('FLASK_ENV') == 'production':
    from whitenoise import WhiteNoise
    app.wsgi_app = WhiteNoise(app.wsgi_app, root='static/', prefix='static/')
    app.wsgi_app.add_files('static/', prefix='static/')

# Configure app based on environment
if os.environ.get('FLASK_ENV') == 'production':
    app.config.update(
        SECRET_KEY=os.environ.get('SECRET_KEY', 'your-secret-key'),
        SESSION_COOKIE_SECURE=True,
        REMEMBER_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        REMEMBER_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax'
    )
else:
    # Development environment configuration
    app.config.update(
        SECRET_KEY='development-key-please-change-in-production',
        SESSION_COOKIE_SECURE=False,  # Allow cookies over HTTP in development
        REMEMBER_COOKIE_SECURE=False,
        SESSION_COOKIE_HTTPONLY=True,
        REMEMBER_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        SESSION_TYPE='filesystem',  # Use filesystem-based sessions
        PERMANENT_SESSION_LIFETIME=timedelta(hours=2)  # Session lasts 2 hours
    )

# Register blueprints
# Temporarily commented out to use app.py /registration route instead of blueprint route
# app.register_blueprint(user_routes)

# Register Jinja2 filters
register_filters(app)

# Initialize Firebase Admin SDK
try:
    if os.environ.get('FIREBASE_CREDENTIALS'):
        # JSON object as string (e.g. from a secret manager or .env — avoid committing it)
        cred_dict = json.loads(os.environ.get('FIREBASE_CREDENTIALS'))
        cred = credentials.Certificate(cred_dict)
        print("Using Firebase credentials from FIREBASE_CREDENTIALS env var")
    elif os.environ.get('GOOGLE_APPLICATION_CREDENTIALS'):
        cred_path = os.environ['GOOGLE_APPLICATION_CREDENTIALS']
        cred = credentials.Certificate(cred_path)
        print(f"Using Firebase credentials from GOOGLE_APPLICATION_CREDENTIALS: {cred_path}")
    elif os.environ.get('FIREBASE_SERVICE_ACCOUNT_PATH'):
        cred_path = os.environ['FIREBASE_SERVICE_ACCOUNT_PATH']
        cred = credentials.Certificate(cred_path)
        print(f"Using Firebase credentials from FIREBASE_SERVICE_ACCOUNT_PATH: {cred_path}")
    else:
        cred = credentials.Certificate('serviceAccountKey.json')
        print("Using Firebase credentials from serviceAccountKey.json")
    
    # Get Firebase API key from .env file
    firebase_api_key = os.environ.get('FIREBASE_API_KEY')
    if not firebase_api_key:
        print("Warning: FIREBASE_API_KEY not found in environment variables")
    else:
        print("Using Firebase API key from environment variables")
    
    # Initialize Firebase with options from serviceAccountKey.json
    firebase_options = {
        'databaseURL': 'https://giir-66ae6-default-rtdb.firebaseio.com',
        'storageBucket': 'giir-66ae6.firebasestorage.app',
        'apiKey': firebase_api_key  # Use API key from .env
    }
    
    # Initialize the Firebase app
    firebase_admin.initialize_app(cred, firebase_options)
    
    # Test Firebase Storage connection
    try:
        bucket = storage.bucket('giir-66ae6.firebasestorage.app')
        print(f"Firebase Storage bucket initialized: {bucket.name}")
        # Test if bucket exists by trying to get its metadata
        try:
            bucket.get_blob('test-connection')  # This will succeed even if blob doesn't exist
            print("Firebase Storage bucket is accessible")
        except Exception as bucket_test:
            print(f"Firebase Storage bucket test: {str(bucket_test)}")
    except Exception as storage_init_error:
        print(f"Firebase Storage initialization warning: {str(storage_init_error)}")
    
    # Store Firebase config in app.config for easier access later
    app.config['FIREBASE_CONFIG'] = {
        'apiKey': firebase_api_key,
        'authDomain': 'giir-66ae6.firebaseapp.com',
        'databaseURL': 'https://giir-66ae6-default-rtdb.firebaseio.com',
        'projectId': 'giir-66ae6',
        'storageBucket': 'giir-66ae6.firebasestorage.app',
    }
    
    print("Firebase initialized successfully")
except Exception as e:
    print(f"Error initializing Firebase: {str(e)}")
    raise

# Initialize Flask-Login
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

# Initialize Resend API
resend.api_key = app.config.get('RESEND_API_KEY')

# Initialize Email Service (using Resend)
email_service = EmailService()

# Add datetime filter for Jinja templates
@app.template_filter('datetime')
def format_datetime(value):
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return value
    else:
        dt = value
    return dt.strftime('%B %d, %Y %I:%M %p')

# Add timezone formatting helper
def format_datetime_with_timezone(date_str, time_str, timezone_str):
    """Format datetime with timezone for consistent display"""
    try:
        # Validate inputs
        if not all([date_str, time_str, timezone_str]):
            raise ValueError(f"Missing required datetime parameters: date={date_str}, time={time_str}, tz={timezone_str}")
        
        # Create datetime object
        dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
        
        # Validate timezone
        try:
            tz = pytz.timezone(timezone_str)
        except Exception as tz_error:
            print(f"Warning: Invalid timezone '{timezone_str}', using UTC instead. Error: {tz_error}")
            tz = pytz.UTC
        
        # Localize the datetime
        local_dt = tz.localize(dt)
        
        print(f"Successfully formatted datetime: {local_dt.isoformat()}")
        return local_dt.isoformat()
    except Exception as e:
        print(f"Error formatting datetime - date_str: {date_str}, time_str: {time_str}, tz: {timezone_str}, Error: {str(e)}")
        import traceback
        traceback.print_exc()
        # Return a fallback ISO format with the date and time
        try:
            dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
            return dt.isoformat()
        except:
            return None

# Add this after app initialization but before routes
@app.template_filter('format_date')
def format_date(date_str):
    if not date_str:
        return ''
    try:
        if isinstance(date_str, str):
            clean_str = date_str.strip()
            if len(clean_str) == 10 and clean_str.count('-') == 2:
                date = datetime.strptime(clean_str, '%Y-%m-%d')
            else:
                date = datetime.fromisoformat(clean_str.replace('Z', '+00:00'))
        else:
            date = date_str
        return date.strftime('%B %d, %Y')
    except Exception:
        return date_str  # Return original string if parsing fails

# Add this configuration after other app configurations
app.config['UPLOAD_FOLDER'] = 'static/uploads/documents'
app.config['MAX_CONTENT_LENGTH'] = 200 * 1024 * 1024  # 200MB max file size
ALLOWED_EXTENSIONS = {'pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'zip', 'tex'}
ALLOWED_ABSTRACT_EXTENSIONS = {'pdf', 'doc', 'docx', 'odt', 'rtf', 'docm', 'dot', 'dotx'}

# Add these constants near the top of the file
ALLOWED_IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp', 'ico', 'tiff', 'tif'}
EXTRA_PAPER_FEE_USD = 50.0

DEFAULT_SEO_TITLE = 'Global Institute on Innovative Research (GIIR)'
DEFAULT_SEO_DESCRIPTION = (
    'GIIR hosts international academic conferences for researchers to submit papers, '
    'present findings, and collaborate globally.'
)
NOINDEX_PATH_PREFIXES = (
    '/admin',
    '/api',
    '/payment',
    '/uploads',
    '/conference-by-code',
)
NOINDEX_PATHS = {
    '/dashboard',
    '/profile',
    '/login',
    '/register',
    '/logout',
    '/forgot-password',
    '/reset-password',
    '/debug-login',
    '/setup-second-admin',
    '/test-email',
    '/download-firebase-file',
    '/change-password',
    '/update-email-preferences',
    '/registration/register',
    '/submit',
}

SITEMAP_PUBLIC_ENDPOINTS = [
    ('home', 'daily', '1.0'),
    ('conference_discover', 'daily', '0.9'),
    ('about', 'monthly', '0.8'),
    ('call_for_papers', 'weekly', '0.8'),
    ('paper_submission', 'weekly', '0.7'),
    ('author_guidelines', 'monthly', '0.7'),
    ('peer_review_process', 'monthly', '0.7'),
    ('venue', 'monthly', '0.7'),
    ('guest_speakers', 'weekly', '0.7'),
    ('video_conference', 'monthly', '0.6'),
    ('registration', 'weekly', '0.8'),
    ('schedule', 'weekly', '0.8'),
    ('downloads', 'weekly', '0.7'),
    ('conference_proceedings', 'weekly', '0.7'),
    ('galleries', 'weekly', '0.7'),
    ('publications', 'weekly', '0.8'),
    ('contact', 'monthly', '0.6'),
    ('guest_speaker_application', 'monthly', '0.5'),
]

# Schedule configuration constants
SCHEDULE_DAYS = [
    'Day 1',
    'Day 2',
    'Day 3',
    'Day 4',
    'Day 5'
]

TRACKS = [
    'Keynote',
    'Technical Track 1',
    'Technical Track 2',
    'Workshop',
    'Panel Discussion',
    'Networking'
]

DEFAULT_THEME = {
    'primary_color': '#007bff',
    'secondary_color': '#6c757d',
    'accent_color': '#28a745',
    'text_color': '#333333',
    'background_color': '#ffffff',
    'header_background': '#f8f9fa',
    'footer_background': '#343a40',
    'hero_text_color': '#ffffff',
    'font_family': "'Roboto', sans-serif",
    'heading_font': "'Poppins', sans-serif"
}

# Default content for home page when Firebase data is unavailable
default_content = {
    'welcome': {
        'title': 'Welcome to Global Conferences',
        'subtitle': 'Global Institute on Innovative Research',
        'conference_date': 'International Conference 2026',
        'message': 'Join us for the premier conference in innovative research'
    },
    'hero': {
        'conference': {
            'name': 'Global Institute on Innovative Research',
            'theme': 'Global Institute on Innovative Research',
            'date': 'TBA',
            'time': 'TBA',
            'city': 'TBA',
            'highlights': 'Keynote Speakers\nTechnical Sessions\nWorkshops\nNetworking Events'
        }
    },
    'vmo': {
        'vision': 'The Global Institute on Innovative Research (GIIR) is geared towards bringing researchers to share their innovative research findings in the global platform',
        'mission': 'GIIR\'s intention is to initiate, develop and promote research in the fields of Social, Economic, Information Technology, Education and Management Sciences',
        'objectives': 'To provide a world class platform for researchers to share their research findings.\nTo encourage researchers to identify significant research issues.\nTo help in the dissemination of researcher\'s work.'
    },
    'footer': {
        'copyright': '© 2026 Global Institute on Innovative Research. All rights reserved.'
    }
}

# Add this near the top with other upload folder configurations
app.config['COMMITTEE_UPLOAD_FOLDER'] = 'static/uploads/committee'

# Update or add these configuration settings
app.config['FIREBASE_API_KEY'] = os.environ.get('FIREBASE_API_KEY')

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def allowed_abstract_file(filename):
    return '.' in filename and \
           filename.rsplit('.', 1)[1].lower() in ALLOWED_ABSTRACT_EXTENSIONS

def allowed_image_file(filename):
    return '.' in filename and \
           filename.rsplit('.', 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS

ALLOWED_VIDEO_EXTENSIONS = {'mp4', 'webm', 'ogg', 'mov', 'm4v'}

def allowed_video_file(filename):
    return '.' in filename and \
           filename.rsplit('.', 1)[1].lower() in ALLOWED_VIDEO_EXTENSIONS

def extract_youtube_id(url):
    """Extract 11-character YouTube video ID from watch, short, embed, or live URLs."""
    if not url:
        return None
    import re
    url = str(url).strip()
    patterns = [
        r'(?:youtube\.com\/watch\?.*v=)([A-Za-z0-9_-]{11})',
        r'(?:youtu\.be\/)([A-Za-z0-9_-]{11})',
        r'(?:youtube\.com\/embed\/)([A-Za-z0-9_-]{11})',
        r'(?:youtube\.com\/shorts\/)([A-Za-z0-9_-]{11})',
        r'(?:youtube\.com\/live\/)([A-Za-z0-9_-]{11})',
        r'^([A-Za-z0-9_-]{11})$'
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None

def compress_image(file, max_size_kb=500):
    """Compress image to reduce file size while maintaining quality"""
    try:
        # Read the image file
        if hasattr(file, 'read'):
            file.seek(0)  # Reset file pointer
            image_data = file.read()
            img = Image.open(BytesIO(image_data))
        else:
            img = Image.open(file)

        # Convert to RGB if necessary
        if img.mode in ('RGBA', 'P'):
            img = img.convert('RGB')

        # Initial quality
        quality = 95
        output = BytesIO()

        # Save with initial quality
        img.save(output, format='JPEG', quality=quality, optimize=True)
        
        # Binary search for optimal quality
        while output.tell() > max_size_kb * 1024 and quality > 10:
            output = BytesIO()
            quality = max(quality - 5, 10)
            img.save(output, format='JPEG', quality=quality, optimize=True)

        output.seek(0)
        return output.getvalue()

    except Exception as e:
        print(f"Error compressing image: {str(e)}")
        # If compression fails, return original file data
        file.seek(0)
        return file.read()

def validate_image(file, image_type='default'):
    """Validate image file based on type (hero or associate)"""
    if not file or not file.filename:
        raise ValueError("No file provided")

    if not allowed_image_file(file.filename):
        raise ValueError("Invalid file type. Only JPG, JPEG, PNG and GIF files are allowed")

    # Read image to validate dimensions
    try:
        img = Image.open(file)
        width, height = img.size
        
        # Different size limits for different image types
        if image_type == 'hero':
            if width > 4000 or height > 4000:
                raise ValueError("Hero image dimensions must be less than 4000x4000 pixels")
        elif image_type == 'associate':
            if width > 1000 or height > 1000:
                raise ValueError("Associate logo dimensions must be less than 1000x1000 pixels")
        else:
            if width > 2000 or height > 2000:
                raise ValueError("Image dimensions must be less than 2000x2000 pixels")
        
        file.seek(0)  # Reset file pointer after reading
        return True
    except Exception as e:
        raise ValueError(f"Invalid image: {str(e)}")

class User(UserMixin):
    def __init__(self, uid, email, full_name, is_admin=False):
        self.id = uid
        self.email = email
        self.full_name = full_name
        self.is_admin = is_admin
        # Additional profile fields
        self.institution = None
        self.department = None
        self.title = None
        self.phone = None
        self.country = None
        self.city = None
        self.bio = None
        self.website = None
        self.created_at = None
        self.updated_at = None
        self.email_preferences = {}

@login_manager.user_loader
def load_user(user_id):
    try:
        user = auth.get_user(user_id)
        # Get additional user data from Realtime Database
        ref = db.reference(f'users/{user_id}')
        user_data = ref.get()
        is_admin = user_data.get('is_admin', False) if user_data else False
        
        # Create user object
        user_obj = User(user.uid, user.email, user.display_name, is_admin)
        
        # Populate additional fields from database
        if user_data:
            user_obj.institution = user_data.get('institution')
            user_obj.department = user_data.get('department')
            user_obj.title = user_data.get('title')
            user_obj.phone = user_data.get('phone')
            user_obj.country = user_data.get('country')
            user_obj.city = user_data.get('city')
            user_obj.bio = user_data.get('bio')
            user_obj.website = user_data.get('website')
            user_obj.created_at = user_data.get('created_at')
            user_obj.updated_at = user_data.get('updated_at')
            user_obj.email_preferences = user_data.get('email_preferences', {})
        
        return user_obj
    except Exception:
        return None

def send_confirmation_email(registration_data):
    return email_service.send_registration_confirmation(registration_data)

# Add this helper function near the top of the file
def get_site_design():
    """Helper function to fetch site design settings"""
    try:
        design_ref = db.reference('site_design')
        return design_ref.get() or DEFAULT_THEME
    except Exception as e:
        print(f"Error fetching site design: {str(e)}")
        return DEFAULT_THEME

def get_public_base_url():
    """Resolve the public site URL for canonical tags and sitemap entries."""
    configured_url = (app.config.get('CONFERENCE_URL') or '').strip()
    if configured_url:
        if not configured_url.startswith(('http://', 'https://')):
            configured_url = f"https://{configured_url.lstrip('/')}"
        return configured_url.rstrip('/')

    fallback_url = (request.url_root or '').strip()
    return fallback_url.rstrip('/')

def build_public_url(path='/'):
    base_url = get_public_base_url()
    normalized_path = path or '/'
    if not normalized_path.startswith('/'):
        normalized_path = f'/{normalized_path}'
    if not base_url:
        return normalized_path
    return f'{base_url}{normalized_path}'

def is_noindex_path(path):
    if path in NOINDEX_PATHS:
        return True
    if any(path.startswith(prefix) for prefix in NOINDEX_PATH_PREFIXES):
        return True

    if path.startswith('/conferences/'):
        private_conference_segments = (
            '/register',
            '/submit-paper',
            '/submissions/',
            '/payment/',
        )
        if any(segment in path for segment in private_conference_segments):
            return True

    return False

def to_sitemap_lastmod(value):
    if not value:
        return None
    text_value = str(value).strip()
    if not text_value:
        return None

    try:
        parsed = datetime.fromisoformat(text_value.replace('Z', '+00:00'))
        return parsed.date().isoformat()
    except Exception:
        pass

    try:
        parsed = datetime.strptime(text_value, '%Y-%m-%d')
        return parsed.date().isoformat()
    except Exception:
        return None

@app.route('/robots.txt')
def robots_txt():
    sitemap_url = build_public_url('/sitemap.xml')
    robots_lines = [
        'User-agent: *',
        'Allow: /',
        'Disallow: /admin/',
        'Disallow: /api/',
        'Disallow: /payment/',
        'Disallow: /dashboard',
        'Disallow: /profile',
        'Disallow: /login',
        'Disallow: /logout',
        'Disallow: /forgot-password',
        'Disallow: /reset-password',
        'Disallow: /submit',
        'Disallow: /uploads/',
        'Disallow: /conference-by-code/',
        f'Sitemap: {sitemap_url}',
    ]
    response = make_response('\n'.join(robots_lines) + '\n')
    response.headers['Content-Type'] = 'text/plain; charset=utf-8'
    return response

@app.route('/sitemap.xml')
def sitemap_xml():
    today_iso = datetime.utcnow().date().isoformat()
    urls = []
    seen = set()

    def add_sitemap_entry(path, changefreq, priority, lastmod=None):
        location = build_public_url(path)
        if location in seen:
            return
        seen.add(location)
        urls.append({
            'loc': location,
            'changefreq': changefreq,
            'priority': priority,
            'lastmod': lastmod or today_iso,
        })

    for endpoint, changefreq, priority in SITEMAP_PUBLIC_ENDPOINTS:
        try:
            add_sitemap_entry(url_for(endpoint), changefreq, priority)
        except Exception:
            continue

    conferences = get_all_conferences() or {}
    for conference_id, conference in conferences.items():
        if not conference:
            continue

        basic_info = conference.get('basic_info', {}) or {}
        settings = conference.get('settings', {}) or {}
        conference_status = (basic_info.get('status') or '').strip().lower()

        if conference_status == 'draft':
            continue
        if not basic_info.get('name'):
            continue

        lastmod = to_sitemap_lastmod(
            basic_info.get('updated_at')
            or conference.get('updated_at')
            or basic_info.get('created_at')
            or conference.get('created_at')
            or basic_info.get('start_date')
        )

        add_sitemap_entry(
            url_for('conference_details', conference_id=conference_id),
            changefreq='weekly',
            priority='0.8',
            lastmod=lastmod,
        )

        if settings.get('gallery_enabled', True):
            add_sitemap_entry(
                url_for('conference_gallery', conference_id=conference_id),
                changefreq='weekly',
                priority='0.6',
                lastmod=lastmod,
            )

    urlset = ET.Element('urlset', xmlns='http://www.sitemaps.org/schemas/sitemap/0.9')
    for entry in urls:
        url_element = ET.SubElement(urlset, 'url')
        ET.SubElement(url_element, 'loc').text = entry['loc']
        ET.SubElement(url_element, 'lastmod').text = entry['lastmod']
        ET.SubElement(url_element, 'changefreq').text = entry['changefreq']
        ET.SubElement(url_element, 'priority').text = entry['priority']

    xml_output = ET.tostring(urlset, encoding='utf-8', xml_declaration=True)
    response = make_response(xml_output)
    response.headers['Content-Type'] = 'application/xml; charset=utf-8'
    return response

@app.route('/')
def home():
    try:
        # Get home content from Firebase
        content_ref = db.reference('home_content')
        home_content = content_ref.get() or {}
        
        # Ensure all required fields exist with defaults
        if not home_content or 'welcome' not in home_content:
            home_content.setdefault('welcome', {})
        home_content['welcome'].setdefault('title', default_content['welcome']['title'])
        home_content['welcome'].setdefault('subtitle', default_content['welcome']['subtitle'])
        home_content['welcome'].setdefault('conference_date', default_content['welcome']['conference_date'])
        home_content['welcome'].setdefault('message', default_content['welcome']['message'])
        home_content['welcome'].setdefault('subtitle_marquee', False)
        
        if 'hero' not in home_content:
            home_content['hero'] = {}
        if 'images' not in home_content['hero']:
            home_content['hero']['images'] = []
        if 'conference' not in home_content['hero']:
            home_content['hero']['conference'] = {}
        home_content['hero']['conference'].setdefault('name', default_content['hero']['conference']['name'])
        home_content['hero']['conference'].setdefault('date', default_content['hero']['conference']['date'])
        home_content['hero']['conference'].setdefault('time', default_content['hero']['conference']['time'])
        home_content['hero']['conference'].setdefault('city', default_content['hero']['conference']['city'])
        home_content['hero']['conference'].setdefault('highlights', default_content['hero']['conference']['highlights'])
        home_content['hero']['conference'].setdefault('show_countdown', False)
        
        if 'vmo' not in home_content:
            home_content['vmo'] = {}
        home_content['vmo'].setdefault('vision', default_content['vmo']['vision'])
        home_content['vmo'].setdefault('mission', default_content['vmo']['mission'])
        home_content['vmo'].setdefault('objectives', default_content['vmo']['objectives'])
        
        if 'associates' not in home_content:
            home_content['associates'] = []
        if 'downloads' not in home_content:
            home_content['downloads'] = []
        
        if 'footer' not in home_content:
            home_content['footer'] = {}
        home_content['footer'].setdefault('contact_email', '')
        home_content['footer'].setdefault('contact_phone', '')
        home_content['footer'].setdefault('address', '')
        home_content['footer'].setdefault('copyright', default_content['footer']['copyright'])
        if 'social_media' not in home_content['footer']:
            home_content['footer']['social_media'] = {}
        home_content['footer']['social_media'].setdefault('facebook', '')
        home_content['footer']['social_media'].setdefault('twitter', '')
        home_content['footer']['social_media'].setdefault('linkedin', '')
        
        # Get speakers for home page display
        speakers_ref = db.reference('speakers')
        speakers_data = speakers_ref.get() or {}
        
        # Convert speakers to list and add ids
        featured_speakers = []
        for key, speaker in speakers_data.items():
            # Only include current speakers, not past ones
            if speaker.get('status') != 'past':
                speaker['id'] = key
                featured_speakers.append(speaker)
            
        # Sort speakers by name and limit to 2 for home page display
        featured_speakers.sort(key=lambda x: x.get('name', '').lower())
        featured_speakers = featured_speakers[:2]  # Only show up to 2 speakers on home page
        
        site_design = get_site_design()

        # Process dynamic featured conferences for home page display
        display_mode = home_content.get('featured_conferences_display_mode', 'manual')
        selected_ids = home_content.get('selected_conference_ids', [])
        all_conferences = get_all_conferences()
        
        home_featured_conferences = []
        if display_mode == 'selected':
            for cid, cdata in all_conferences.items():
                if cid in selected_ids and cdata and cdata.get('basic_info'):
                    conf_entry = dict(cdata)   # shallow copy — prevents all entries sharing the same dict
                    conf_entry['id'] = cid
                    home_featured_conferences.append(conf_entry)
        elif display_mode == 'all_active':
            for cid, cdata in all_conferences.items():
                if cdata and cdata.get('basic_info'):
                    status = cdata['basic_info'].get('status', '').lower()
                    if status in ['active', 'upcoming', 'open']:
                        conf_entry = dict(cdata)   # shallow copy — prevents all entries sharing the same dict
                        conf_entry['id'] = cid
                        home_featured_conferences.append(conf_entry)
        
        # Support both new 'conference_theme_overrides' and migrated old 'conference_name_overrides'
        theme_overrides = (
            home_content.get('conference_theme_overrides')
            or home_content.get('conference_name_overrides')
            or {}
        )

        return render_template('user/home.html', 
                            home_content=home_content,
                            site_design=site_design,
                            featured_speakers=featured_speakers,
                            home_featured_conferences=home_featured_conferences,
                            display_mode=display_mode,
                            conference_theme_overrides=theme_overrides,
                            page_name='home')
    except Exception as e:
        print(f"Error loading home content: {str(e)}")
        return render_template('user/home.html', 
                            home_content=default_content,
                            featured_speakers=[],
                            home_featured_conferences=[],
                            display_mode='manual',
                            site_design=DEFAULT_THEME,
                            page_name='home')

@app.route('/about')
def about():
    try:
        # Get about content from Firebase Realtime Database
        about_ref = db.reference('about_content')
        about_content = about_ref.get() or {
            'overview': {
                'title': 'About Global Conferences',
                'description': 'Global Conferences brings together leading researchers, practitioners, and industry experts from around the world.',
                'stats': {
                    'attendees': '500+',
                    'countries': '50+',
                    'papers': '200+',
                    'speakers': '30+'
                }
            },
            'objectives': [
                {
                    'icon': 'fa-lightbulb',
                    'title': 'Knowledge Exchange',
                    'description': 'Facilitate the exchange of innovative ideas and research findings'
                },
                {
                    'icon': 'fa-users',
                    'title': 'Networking',
                    'description': 'Create opportunities for networking and collaboration'
                },
                {
                    'icon': 'fa-chart-line',
                    'title': 'Research Impact',
                    'description': 'Showcase cutting-edge research and its potential impact'
                }
            ],
            'committee': [
                {
                    'role': 'Conference Chair',
                    'name': 'Prof. Sarah Johnson',
                    'affiliation': 'Stanford University, USA',
                    'expertise': ['Artificial Intelligence', 'Machine Learning']
                }
            ],
            'past_conferences': [],
            'future_conference': {
                'enabled': False,
                'year': '',
                'title': '',
                'platform': 'Physical',
                'dates': []
            }
        }
        
        return render_template('user/about.html', about_content=about_content, site_design=get_site_design())
    except Exception as e:
        flash(f'Error loading about content: {str(e)}', 'error')
        return render_template('user/about.html', about_content={
            'overview': {
                'title': 'About Global Conferences',
                'description': 'Global Conferences brings together leading researchers, practitioners, and industry experts from around the world.',
                'stats': {
                    'attendees': '500+',
                    'countries': '50+',
                    'papers': '200+',
                    'speakers': '30+'
                }
            }
        }, site_design=get_site_design())

@app.route('/call-for-papers')
def call_for_papers():
    # Get call for papers content from Firebase
    cfp_content = db.reference('call_for_papers_content').get() or {}
    
    print(f"DEBUG - User CFP - Content from database: {cfp_content}")
    
    # Set up default values if they don't exist in the fetched data
    if 'page_header' not in cfp_content:
        cfp_content['page_header'] = {
            'title': 'Call for Papers',
            'subtitle': 'Submit your research to be part of Global Conferences'
        }
        
    if 'cta' not in cfp_content:
        cfp_content['cta'] = {
            'submit_button_text': 'Submit Your Paper',
            'template_button_text': 'Download Template',
            'template_url': '#'
        }
        
    # Ensure other required sections exist with default values
    if 'topics_intro' not in cfp_content:
        cfp_content['topics_intro'] = 'We invite high-quality original research papers in the following areas (but not limited to):'
    
    if 'topics' not in cfp_content:
        print("DEBUG - User CFP - No topics found, using defaults")
        cfp_content['topics'] = [
            {
                'title': 'Artificial Intelligence & Machine Learning',
                'subtopics': ['Deep Learning and Neural Networks', 'Natural Language Processing', 'Computer Vision and Pattern Recognition', 'Reinforcement Learning', 'AI Ethics and Fairness']
            },
            {
                'title': 'Data Science & Analytics',
                'subtopics': ['Big Data Analytics', 'Predictive Analytics', 'Data Mining', 'Business Intelligence', 'Statistical Analysis']
            }
        ]
    else:
        print(f"DEBUG - User CFP - Topics from database: {cfp_content['topics']}")
    
    if 'important_dates' not in cfp_content:
        cfp_content['important_dates'] = [
            {
                'icon': 'fas fa-paper-plane',
                'title': 'Paper Submission',
                'date': 'March 15, 2024',
                'time': '23:59 GMT'
            },
            {
                'icon': 'fas fa-envelope-open-text',
                'title': 'Notification of Acceptance',
                'date': 'April 30, 2024',
                'time': '23:59 GMT'
            }
        ]
    
    if 'submission_guidelines' not in cfp_content:
        cfp_content['submission_guidelines'] = [
            {
                'title': 'Paper Format',
                'guideline_items': ['Papers must be written in English', 'Maximum length: 8 pages including figures and references']
            },
            {
                'title': 'Review Process',
                'guideline_items': ['Double-blind peer review', 'Minimum three reviewers per paper']
            }
        ]
    else:
        # Convert any guideline dictionaries to objects with proper properties to avoid the items() method conflict
        structured_guidelines = []
        for guideline in cfp_content['submission_guidelines']:
            if isinstance(guideline, dict):
                guideline_obj = {}
                
                # Copy all properties except 'items'
                for key, value in guideline.items():
                    if key != 'items':
                        guideline_obj[key] = value
                
                # Add 'guideline_items' property instead of 'items' to avoid the method name conflict
                if 'items' in guideline and isinstance(guideline['items'], list):
                    guideline_obj['guideline_items'] = guideline['items']
                else:
                    guideline_obj['guideline_items'] = []
                
                structured_guidelines.append(guideline_obj)
            else:
                # If it's not a dict, create a basic structure
                structured_guidelines.append({
                    'title': 'Guideline',
                    'guideline_items': []
                })
                
        cfp_content['submission_guidelines'] = structured_guidelines
    
    return render_template('user/call_for_papers.html', site_design=get_site_design(), cfp_content=cfp_content)

@app.route('/paper-submission', methods=['GET', 'POST'])
@login_required
def paper_submission():
    # Get paper submission settings from Firebase
    settings_ref = db.reference('paper_submission_settings')
    paper_settings = settings_ref.get() or {}
    
    # Get all conferences for selection
    conferences = get_all_conferences()
    
    # Filter conferences that have paper submission enabled
    available_conferences = {}
    for conf_id, conf_data in conferences.items():
        if (conf_data and 'basic_info' in conf_data and 
            conf_data.get('settings', {}).get('paper_submission_enabled', True)):  # Default to True for backward compatibility
            available_conferences[conf_id] = conf_data

    # Calculate per-conference submission counts for the current user
    user_submission_counts = {}
    for conf_id in available_conferences:
        user_submission_counts[conf_id] = get_conference_submission_count(current_user.id, conf_id)
    
    if request.method == 'POST':
        try:
            # Get conference selection
            selected_conference_id = request.form.get('conference_id')
            
            # Get registration type preference
            registration_type = request.form.get('registration_type', 'student_author')
            
            # If multiple conferences available, require selection
            if len(available_conferences) > 1 and not selected_conference_id:
                flash('Please select a conference for your paper submission.', 'error')
                return render_template('user/papers/submit.html', 
                                     site_design=get_site_design(),
                                     conferences=available_conferences,
                                     paper_settings=paper_settings,
                                     user_submission_counts=user_submission_counts,
                                     extra_paper_fee=EXTRA_PAPER_FEE_USD)
            
            # If only one conference or none selected, use first/default
            if not selected_conference_id and available_conferences:
                selected_conference_id = list(available_conferences.keys())[0]

            # Get initial submission count
            initial_count = get_conference_submission_count(current_user.id, selected_conference_id) if selected_conference_id else 0
            
            # Process authors (shared across all papers)
            authors = []
            author_count = 0
            while f'authors[{author_count}][name]' in request.form:
                author = {
                    'name': request.form.get(f'authors[{author_count}][name]'),
                    'email': request.form.get(f'authors[{author_count}][email]'),
                    'institution': request.form.get(f'authors[{author_count}][institution]')
                }
                if all(author.values()):  # Only add if all fields are filled
                    authors.append(author)
                author_count += 1

            if not authors:
                flash('At least one author is required.', 'error')
                return redirect(url_for('paper_submission'))

            # Process papers - handle both paper 1 and paper 2
            papers_submitted = 0
            paper_count = 0
            submitted_papers = []

            while f'papers[{paper_count}][title]' in request.form:
                paper_title = request.form.get(f'papers[{paper_count}][title]', '').strip()
                paper_abstract = request.form.get(f'papers[{paper_count}][abstract]', '').strip()
                research_area = request.form.get(f'papers[{paper_count}][research_area]', '').strip()
                presentation_type = request.form.get(f'papers[{paper_count}][presentation_type]', '').strip()
                keywords_str = request.form.get(f'papers[{paper_count}][keywords]', '').strip()

                # Skip empty papers
                if not paper_title or not paper_abstract:
                    paper_count += 1
                    continue

                # Check file upload
                file_key = f'papers[{paper_count}][file]'
                if file_key not in request.files:
                    flash(f'Please upload a file for Paper {paper_count + 1}.', 'error')
                    return redirect(url_for('paper_submission'))

                file = request.files[file_key]
                if not file or not file.filename:
                    flash(f'Please select a file for Paper {paper_count + 1}.', 'error')
                    return redirect(url_for('paper_submission'))

                if not allowed_abstract_file(file.filename):
                    flash(f'Only PDF and Word documents (.pdf, .doc, .docx, .odt, .rtf) are allowed for Paper {paper_count + 1}.', 'error')
                    return redirect(url_for('paper_submission'))

                # Enforce max papers constraint
                if initial_count + papers_submitted >= 2:
                    flash(f'You can only submit a maximum of 2 papers per conference. You are trying to submit {papers_submitted + 1} paper(s).', 'error')
                    return redirect(url_for('paper_submission'))

                # Read file data
                file_data = file.read()

                file_content_type = file.content_type
                if not file_content_type or file_content_type == 'application/octet-stream':
                    guessed_ct, _ = mimetypes.guess_type(file.filename)
                    file_content_type = guessed_ct or 'application/octet-stream'

                # Create paper data
                paper_data = {
                    'conference_id': selected_conference_id,
                    'user_id': current_user.id,
                    'user_email': current_user.email,
                    'paper_title': paper_title,
                    'paper_abstract': paper_abstract,
                    'presentation_type': presentation_type,
                    'research_area': research_area,
                    'keywords': [k.strip() for k in keywords_str.split(',') if k.strip()],
                    'submitted_at': datetime.now().isoformat(),
                    'status': 'pending',
                    'authors': authors,
                    'review_comments': '',
                    'reviewed_by': '',
                    'updated_at': datetime.now().isoformat(),
                    'file_data': None,
                    'file_name': secure_filename(file.filename),
                    'file_type': file_content_type,
                    'file_size': len(file_data),
                    'registration_type': registration_type
                }

                # Store paper in Firebase
                if selected_conference_id:
                    papers_ref = db.reference(f'conferences/{selected_conference_id}/paper_submissions')
                else:
                    papers_ref = db.reference('papers')
                
                new_paper = papers_ref.push(paper_data)
                paper_id = new_paper.key

                # Upload to Firebase Storage
                try:
                    bucket = storage.bucket()
                    folder = f"papers/{selected_conference_id}/{paper_id}" if selected_conference_id else f"papers/global/{paper_id}"
                    safe_filename = secure_filename(file.filename)
                    storage_path = f"{folder}/{safe_filename}"
                    
                    blob = bucket.blob(storage_path)
                    blob.upload_from_string(file_data, content_type=file_content_type)
                    blob.make_public()
                    
                    # Update database with storage details
                    new_paper.update({
                        'file_storage_path': storage_path,
                        'file_url': blob.public_url
                    })
                except Exception as storage_err:
                    print(f"Error uploading paper to Firebase Storage: {str(storage_err)}")
                    new_paper.delete()
                    raise Exception(f"Failed to upload paper file to storage: {str(storage_err)}")

                # Store in user's submissions
                if selected_conference_id:
                    user_submissions_ref = db.reference(f'user_paper_submissions/{current_user.id}')
                    user_submissions_ref.push({
                        'conference_id': selected_conference_id,
                        'paper_id': paper_id,
                        'paper_title': paper_title,
                        'conference_name': available_conferences.get(selected_conference_id, {}).get('basic_info', {}).get('name', 'Unknown Conference'),
                        'status': 'pending',
                        'submitted_at': datetime.now().isoformat()
                    })

                submitted_papers.append({
                    'title': paper_title,
                    'id': paper_id,
                    'type': presentation_type
                })
                
                papers_submitted += 1
                paper_count += 1

            if papers_submitted == 0:
                flash('Please provide at least one paper with all required fields.', 'error')
                return redirect(url_for('paper_submission'))

            # Send confirmation emails for all submitted papers
            try:
                conference_name = available_conferences.get(selected_conference_id, {}).get('basic_info', {}).get('name', 'Conference')
                email_service.send_paper_confirmation({
                    'authors': authors,
                    'papers': submitted_papers,
                    'user_email': current_user.email,
                    'conference_name': conference_name,
                    'paper_count': papers_submitted
                })
            except Exception as e:
                print(f"Error sending confirmation email: {str(e)}")

            # Notify admin emails of each new submission
            try:
                admin_emails = get_submission_notification_emails()
                if admin_emails:
                    for sp in submitted_papers:
                        email_service.send_submission_notification_to_admins(admin_emails, {
                            'paper_title': sp.get('title', 'Untitled'),
                            'paper_id': sp.get('id', ''),
                            'conference_name': conference_name,
                            'authors': authors,
                            'submitter_email': current_user.email,
                            'presentation_type': sp.get('type', '')
                        })
            except Exception as e:
                print(f"Error sending submission notification to admins: {str(e)}")

            # Create or update registration with selected type
            try:
                registration_id, existing_registration = get_user_conference_registration(current_user.id, selected_conference_id)
                
                if not existing_registration:
                    # Create new registration with the selected type
                    fees = get_registration_fees(selected_conference_id) or {}
                    current_period = get_current_registration_period()
                    
                    pricing = calculate_conference_registration_pricing(
                        user_id=current_user.id,
                        conference_id=selected_conference_id,
                        fees=fees,
                        registration_period=current_period,
                        registration_type=registration_type,
                        workshop=False,
                        banquet=False
                    )
                    
                    now_iso = datetime.now().isoformat()
                    full_name = current_user.full_name or current_user.email.split('@')[0]
                    conference = get_conference_data(selected_conference_id)
                    
                    registration_record = {
                        'user_id': current_user.id,
                        'full_name': full_name,
                        'email': current_user.email,
                        'phone': getattr(current_user, 'phone', ''),
                        'conference_id': selected_conference_id,
                        'conference_code': conference.get('conference_code', ''),
                        'conference_name': conference.get('basic_info', {}).get('name', 'Conference'),
                        'registration_type': registration_type,
                        'registration_period': current_period,
                        'institution': '',
                        'country': '',
                        'total_amount': pricing['total_amount'],
                        'extra_paper': pricing['extra_paper_count'] > 0,
                        'extra_paper_count': pricing['extra_paper_count'],
                        'extra_paper_fee_per_item': pricing['extra_paper_fee_per_item'],
                        'extra_paper_fee_total': pricing['extra_paper_fee_total'],
                        'workshop': False,
                        'banquet': False,
                        'payment_status': 'pending',
                        'payment_method': '',
                        'payment_unlocked': False,  # Locked until paper is accepted
                        'paper_status': 'pending',
                        'workflow_status': 'paper_submitted_payment_locked',
                        'submission_date': now_iso,
                        'created_at': now_iso,
                        'updated_at': now_iso
                    }
                    
                    registrations_ref = db.reference('registrations')
                    new_registration = registrations_ref.push(registration_record)
            except Exception as e:
                print(f"Error creating registration from paper submission: {str(e)}")

            flash(f'{papers_submitted} paper(s) submitted successfully to {conference_name}! Check your email for confirmation.', 'success')
            return redirect(url_for('dashboard'))
            
        except Exception as e:
            print(f"Error submitting paper: {str(e)}")  # Log the error
            flash(f'Error submitting paper: {str(e)}', 'error')
            return render_template('user/papers/submit.html', 
                                 site_design=get_site_design(),
                                 conferences=available_conferences,
                                 paper_settings=paper_settings,
                                 user_submission_counts=user_submission_counts,
                                 extra_paper_fee=EXTRA_PAPER_FEE_USD)

    return render_template('user/papers/submit.html', 
                         site_design=get_site_design(),
                         conferences=available_conferences,
                         paper_settings=paper_settings,
                         user_submission_counts=user_submission_counts,
                         extra_paper_fee=EXTRA_PAPER_FEE_USD)

@app.route('/author-guidelines')
def author_guidelines():
    try:
        # Get guidelines from Firebase
        guidelines_ref = db.reference('author_guidelines')
        guidelines = guidelines_ref.get() or {}
        
        return render_template('user/papers/guidelines.html', 
                             guidelines=guidelines,
                             site_design=get_site_design())
    except Exception:
        flash('Error loading author guidelines.', 'error')
        return redirect(url_for('home'))


@app.route('/peer-review-process')
def peer_review_process():
    """Static page describing GIIR peer review workflow."""
    return render_template('user/peer_review_process.html', site_design=get_site_design())


@app.route('/venue')
def venue():
    # Get the venue data from Firebase Realtime Database
    venue_details = None
    try:
        venue_ref = db.reference('venue_details')
        venue_details = venue_ref.get()
    except Exception as e:
        print(f"Error getting venue details: {str(e)}")
        
    return render_template('user/venue.html', venue_details=venue_details, site_design=get_site_design())

@app.route('/guest-speakers')
def guest_speakers():
    try:
        # Get speakers from Firebase
        speakers_ref = db.reference('speakers')
        speakers_data = speakers_ref.get() or {}
        
        # Convert to list and add IDs
        all_speakers = []
        current_speakers = []
        past_speakers = []
        
        for key, speaker in speakers_data.items():
            speaker['id'] = key  # Add the Firebase key as id
            all_speakers.append(speaker)
            
            # Add to appropriate list based on status
            if speaker.get('status') == 'past':
                past_speakers.append(speaker)
            else:
                # Default to current if status is not set or is 'current'
                current_speakers.append(speaker)
        
        # Sort speakers by name
        all_speakers.sort(key=lambda x: x.get('name', '').lower())
        current_speakers.sort(key=lambda x: x.get('name', '').lower())
        past_speakers.sort(key=lambda x: x.get('name', '').lower())
        
        return render_template('user/guest_speakers.html', 
                             site_design=get_site_design(),
                             speakers=all_speakers,
                             current_speakers=current_speakers,
                             past_speakers=past_speakers)
                             
    except Exception as e:
        print(f"Error loading guest speakers: {str(e)}")
        flash('Error loading guest speakers content.', 'error')
        return render_template('user/guest_speakers.html', 
                             site_design=get_site_design(),
                             speakers=[],
                             current_speakers=[],
                             past_speakers=[])

@app.route('/video-conference')
def video_conference():
    return render_template('user/video_conference.html', site_design=get_site_design())

@app.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    if request.method == 'POST':
        try:
            # Get form data
            full_name = request.form.get('full_name', '').strip()
            institution = request.form.get('institution', '').strip()
            department = request.form.get('department', '').strip()
            title = request.form.get('title', '').strip()
            phone = request.form.get('phone', '').strip()
            country = request.form.get('country', '').strip()
            city = request.form.get('city', '').strip()
            bio = request.form.get('bio', '').strip()
            website = request.form.get('website', '').strip()
            
            # Validate required fields
            if not full_name:
                flash('Full name is required', 'error')
                return render_template('user/account/profile.html', site_design=get_site_design())
            
            # Update user data in Firebase Realtime Database
            user_ref = db.reference(f'users/{current_user.id}')
            user_data = user_ref.get() or {}
            
            # Update user data
            user_data.update({
                'full_name': full_name,
                'institution': institution,
                'department': department,
                'title': title,
                'phone': phone,
                'country': country,
                'city': city,
                'bio': bio,
                'website': website,
                'updated_at': datetime.now().isoformat()
            })
            
            # Save to database
            user_ref.set(user_data)
            
            # Update current user object
            current_user.full_name = full_name
            current_user.institution = institution
            current_user.department = department
            current_user.title = title
            current_user.phone = phone
            current_user.country = country
            current_user.city = city
            current_user.bio = bio
            current_user.website = website
            
            flash('Profile updated successfully!', 'success')
            
        except Exception as e:
            print(f"Error updating profile: {str(e)}")
            flash('Error updating profile. Please try again.', 'error')
    
    # Get user data for display
    try:
        # Reload user data to ensure we have the latest information
        user_ref = db.reference(f'users/{current_user.id}')
        user_data = user_ref.get() or {}
        
        # Update current user object with latest data
        if user_data:
            current_user.full_name = user_data.get('full_name', current_user.full_name)
            current_user.institution = user_data.get('institution')
            current_user.department = user_data.get('department')
            current_user.title = user_data.get('title')
            current_user.phone = user_data.get('phone')
            current_user.country = user_data.get('country')
            current_user.city = user_data.get('city')
            current_user.bio = user_data.get('bio')
            current_user.website = user_data.get('website')
            current_user.created_at = user_data.get('created_at')
            current_user.updated_at = user_data.get('updated_at')
            current_user.email_preferences = user_data.get('email_preferences', {})
        
        # Get user's registrations
        registrations_ref = db.reference('registrations')
        all_registrations = registrations_ref.get() or {}
        user_registrations = {k: v for k, v in all_registrations.items() 
                            if v.get('user_id') == current_user.id}
        
        # Get user's paper submissions
        submissions_ref = db.reference('papers')
        all_submissions = submissions_ref.get() or {}
        user_submissions = {k: v for k, v in all_submissions.items() 
                          if v.get('user_id') == current_user.id}
        
        # Get conferences data
        conferences_ref = db.reference('conferences')
        conferences = conferences_ref.get() or {}
        
        return render_template('user/account/profile.html', 
                            site_design=get_site_design(),
                            registrations=user_registrations,
                            submissions=user_submissions,
                            conferences=conferences)
                            
    except Exception as e:
        print(f"Error loading profile data: {str(e)}")
        return render_template('user/account/profile.html', 
                            site_design=get_site_design(),
                            registrations={},
                            submissions={},
                            conferences={})

@app.route('/change-password', methods=['POST'])
@login_required
def change_password():
    try:
        current_password = request.form.get('current_password')
        new_password = request.form.get('new_password')
        confirm_new_password = request.form.get('confirm_new_password')
        
        # Validate inputs
        if not all([current_password, new_password, confirm_new_password]):
            flash('All password fields are required', 'error')
            return redirect(url_for('profile'))
        
        if new_password != confirm_new_password:
            flash('New passwords do not match', 'error')
            return redirect(url_for('profile'))
        
        if len(new_password) < 8:
            flash('New password must be at least 8 characters long', 'error')
            return redirect(url_for('profile'))
        
        # For now, we'll implement a simple password change
        # In a production environment, you'd want to verify the current password
        # and use Firebase Auth to update the password
        
        flash('Password change functionality is not yet implemented. Please contact support.', 'info')
        return redirect(url_for('profile'))
        
    except Exception as e:
        print(f"Error changing password: {str(e)}")
        flash('Error changing password. Please try again.', 'error')
        return redirect(url_for('profile'))

@app.route('/update-email-preferences', methods=['POST'])
@login_required
def update_email_preferences():
    try:
        # Get email preferences from form
        notify_registration = 'notify_registration' in request.form
        notify_papers = 'notify_papers' in request.form
        notify_announcements = 'notify_announcements' in request.form
        notify_schedule = 'notify_schedule' in request.form
        
        # Update user's email preferences in database
        user_ref = db.reference(f'users/{current_user.id}')
        user_data = user_ref.get() or {}
        
        if 'email_preferences' not in user_data:
            user_data['email_preferences'] = {}
        
        user_data['email_preferences'].update({
            'notify_registration': notify_registration,
            'notify_papers': notify_papers,
            'notify_announcements': notify_announcements,
            'notify_schedule': notify_schedule,
            'updated_at': datetime.now().isoformat()
        })
        
        user_ref.set(user_data)
        
        # Update current user object
        if not hasattr(current_user, 'email_preferences'):
            current_user.email_preferences = {}
        current_user.email_preferences.update({
            'notify_registration': notify_registration,
            'notify_papers': notify_papers,
            'notify_announcements': notify_announcements,
            'notify_schedule': notify_schedule
        })
        
        flash('Email preferences updated successfully!', 'success')
        
    except Exception as e:
        print(f"Error updating email preferences: {str(e)}")
        flash('Error updating email preferences. Please try again.', 'error')
    
    return redirect(url_for('profile'))

@app.route('/debug-login', methods=['GET', 'POST'])
def debug_login():
    """
    Debug version of login for troubleshooting
    SECURITY: Only available in development environment
    """
    # Disable debug login in production
    if os.environ.get('FLASK_ENV') == 'production':
        flash('Debug login is not available in production', 'error')
        return redirect(url_for('login'))
    
    if request.method == 'POST':
        email = request.form.get('email')
        password = request.form.get('password')
        
        # Log attempt without sensitive data
        logger.info(f"Debug login attempt for email: {email}")
        
        # Strip whitespace from inputs to prevent login issues
        email = email.strip() if email else ""
        password = password.strip() if password else ""
        
        try:
            # Check if the user exists in Firebase Auth
            user = auth.get_user_by_email(email)
            logger.debug(f"User found in Firebase Auth: {user.uid}")
            
            # For the admin user, verify password from config
            admin_email = Config.ADMIN_EMAIL
            admin_password = Config.ADMIN_PASSWORD
            
            # Check if this is admin login
            if email == admin_email:
                if password != admin_password:
                    logger.warning(f"Debug login: Admin password mismatch for {email}")
                    flash('Invalid email or password', 'error')
                    return render_template('debug_login.html', site_design=get_site_design())
            
            # Get user data from Realtime Database
            ref = db.reference(f'users/{user.uid}')
            user_data = ref.get()
            
            # If user data doesn't exist in Realtime DB, create it
            if not user_data:
                is_admin_user = (email == admin_email)
                user_data = {
                    'email': email,
                    'full_name': user.display_name or email.split('@')[0],
                    'created_at': datetime.now().isoformat(),
                    'is_admin': is_admin_user
                }
                ref.set(user_data)
            
            is_admin = user_data.get('is_admin', False)
            display_name = user_data.get('full_name', email.split('@')[0])
            
            # Create User object and login
            user_obj = User(user.uid, email, display_name, is_admin)
            login_user(user_obj)
            
            flash('Logged in successfully!', 'success')
            
            # Redirect admin users to admin dashboard
            if is_admin:
                return redirect(url_for('admin_dashboard'))
            return redirect(url_for('dashboard'))
                
        except auth.UserNotFoundError:
            logger.warning(f"Debug login: User not found: {email}")
            flash('Invalid email or password', 'error')
            return render_template('debug_login.html', site_design=get_site_design())
        except Exception as e:
            logger.error(f"Debug login error: {str(e)}")
            flash('Login error occurred', 'error')
            return render_template('debug_login.html', site_design=get_site_design())
            
    return render_template('debug_login.html', site_design=get_site_design())

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email')
        password = request.form.get('password')
        
        # Strip whitespace from inputs to prevent login issues
        email = email.strip() if email else ""
        password = password.strip() if password else ""
        
        try:
            # Instead of trying to validate the login via REST API, we'll use Firebase Admin SDK
            # to retrieve the user, and if found, we'll assume the login is correct for now
            # This is a temporary workaround until we can fix the API key issue
            
            try:
                # Check if the user exists in Firebase Auth
                user = auth.get_user_by_email(email)
                
                # For the admin user, verify password from config
                # For other users, we'll assume they exist and can login (since Firebase created them)
                admin_email = Config.ADMIN_EMAIL
                admin_password = Config.ADMIN_PASSWORD
                
                # Check if this is admin login
                if email == admin_email:
                    if password != admin_password:
                        flash('Invalid email or password', 'error')
                        return render_template('user/auth/login.html', site_design=get_site_design())
                
                # At this point, either:
                # 1. It's the admin with correct password
                # 2. It's a regular user who exists in Firebase (password was validated during registration)
                
                # Get user data from Realtime Database
                ref = db.reference(f'users/{user.uid}')
                user_data = ref.get()
                
                # If user data doesn't exist in Realtime DB, create it
                if not user_data:
                    is_admin_user = (email == Config.ADMIN_EMAIL)
                    user_data = {
                        'email': email,
                        'full_name': user.display_name or email.split('@')[0],
                        'created_at': datetime.now().isoformat(),
                        'is_admin': is_admin_user
                    }
                    ref.set(user_data)
                
                is_admin = user_data.get('is_admin', False)
                display_name = user_data.get('full_name', email.split('@')[0])
                
                # Create User object and login
                user_obj = User(user.uid, email, display_name, is_admin)
                
                # Set session to permanent for better session persistence
                session.permanent = True
                
                login_user(user_obj, remember=True)
                
                flash('Logged in successfully!', 'success')
                
                # Check if there's a registration selection in session
                if 'registration_type' in session and 'registration_period' in session:
                    reg_type = session.pop('registration_type')
                    reg_period = session.pop('registration_period')
                    return redirect(url_for('registration_form', type=reg_type, period=reg_period))
                
                # Check for next parameter
                next_page = request.args.get('next')
                if next_page:
                    return redirect(next_page)
                
                # Redirect admin users to admin dashboard
                if is_admin:
                    return redirect(url_for('admin_dashboard'))
                return redirect(url_for('dashboard'))
                    
            except auth.UserNotFoundError:
                flash('Invalid email or password', 'error')
                return render_template('user/auth/login.html', site_design=get_site_design())
                
        except Exception as e:
            print(f"Login error: {str(e)}")
            flash('Login error occurred', 'error')
            
    return render_template('user/auth/login.html', site_design=get_site_design())

@app.route('/register', methods=['GET', 'POST'])
def register_account():
    if request.method == 'POST':
        email = request.form.get('email')
        password = request.form.get('password')
        confirm_password = request.form.get('confirm_password')
        full_name = request.form.get('full_name')
        terms = request.form.get('terms')

        if not terms:
            flash('You must accept the terms and conditions.', 'error')
            return render_template('user/register.html', site_design=get_site_design())

        if password != confirm_password:
            flash('Passwords do not match.', 'error')
            return render_template('user/register.html', site_design=get_site_design())

        try:
            # Create user in Firebase Authentication
            user = auth.create_user(
                email=email,
                password=password,
                display_name=full_name
            )
            
            # User data for database and email
            user_data = {
                'email': email,
                'full_name': full_name,
                'created_at': datetime.now().isoformat(),
                'is_admin': False  # Default to normal user
            }
            
            # Store additional user data in Realtime Database
            ref = db.reference('users')
            ref.child(user.uid).set(user_data)
            
            # Try to send welcome email (non-blocking)
            try:
                email_service.send_welcome_email(user_data)
            except Exception as e:
                print(f"Warning: Could not send welcome email: {str(e)}")
                # Continue with registration even if email fails
            
            flash('Account created successfully! You can now login.', 'success')
            return redirect(url_for('login'))
        except Exception as e:
            flash(f'Error creating account: {str(e)}', 'error')
            return render_template('user/register.html', site_design=get_site_design())
    
    return render_template('user/register.html', site_design=get_site_design())

@app.route('/logout')
@login_required
def logout():
    logout_user()
    flash('Logged out successfully!', 'success')
    return redirect(url_for('home'))

@app.route('/registration')
def registration():
    try:
        print("DEBUG: Starting registration page load")
        
        # Get registration fees from Firebase
        fees_ref = db.reference('registration_fees')
        fees = fees_ref.get()
        print(f"DEBUG: Loaded fees: {fees is not None}")
        
        # Get all available conferences
        all_conferences = get_all_conferences()
        print(f"DEBUG: Total conferences from get_all_conferences(): {len(all_conferences) if all_conferences else 0}")
        
        # Filter to show only active and upcoming conferences with registration enabled
        available_conferences = {}
        
        # Use South African Standard Time (UTC+02:00) for all comparisons
        sast_tz = pytz.timezone('Africa/Johannesburg')
        now = datetime.now(sast_tz)
        
        # Helper to parse to SAST aware datetimes
        def _parse_date(value):
            """Parse to timezone-aware datetime in SAST."""
            try:
                if not value:
                    return None
                text = str(value)
                dt = None
                try:
                    dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
                except Exception:
                    dt = datetime.strptime(text, '%Y-%m-%d')
                if getattr(dt, 'tzinfo', None) is None:
                    dt = sast_tz.localize(dt)
                else:
                    dt = dt.astimezone(sast_tz)
                return dt
            except Exception:
                return None
        
        for conf_id, conf_data in all_conferences.items():
            if not conf_data:
                continue
                
            # Ensure basic_info exists
            if 'basic_info' not in conf_data:
                conf_data['basic_info'] = {}
            
            # Get admin-provided status
            admin_status = (conf_data.get('basic_info', {}).get('status') or 
                          conf_data.get('settings', {}).get('status', 'draft')).strip().lower()
            
            # Parse dates
            start_dt = _parse_date(conf_data.get('basic_info', {}).get('start_date'))
            end_dt = _parse_date(conf_data.get('basic_info', {}).get('end_date'))
            
            # AUTO-COMPUTE status based on dates (prioritize date-based logic)
            computed_status = None
            if start_dt and end_dt:
                if now > end_dt:
                    # Conference has ENDED - ALWAYS mark as past
                    computed_status = 'past'
                elif now < start_dt:
                    # Conference hasn't STARTED yet
                    # Allow admin to set as 'active' for early registration/submissions
                    if admin_status == 'active':
                        computed_status = 'active'
                    else:
                        computed_status = 'upcoming'
                else:
                    # Conference is ONGOING
                    computed_status = 'active'
            elif end_dt and now > end_dt:
                computed_status = 'past'
            elif start_dt and now < start_dt:
                computed_status = 'upcoming'
            else:
                # No dates available, use admin status
                computed_status = admin_status if admin_status else 'draft'
            
            # Normalize status in basic_info
            conf_data['basic_info']['status'] = computed_status
            
            # Ensure past conferences have registration/submission disabled
            if computed_status == 'past':
                if 'settings' not in conf_data:
                    conf_data['settings'] = {}
                conf_data['settings']['registration_enabled'] = False
                conf_data['settings']['paper_submission_enabled'] = False
            
            # Check if registration is enabled
            registration_enabled = conf_data.get('settings', {}).get('registration_enabled', False)
            
            print(f"DEBUG: Conference {conf_id}:")
            print(f"  - Name: {conf_data.get('basic_info', {}).get('name', 'Unknown')}")
            print(f"  - Status: {computed_status}")
            print(f"  - Registration Enabled: {registration_enabled}")
            print(f"  - Start Date: {conf_data.get('basic_info', {}).get('start_date')}")
            print(f"  - End Date: {conf_data.get('basic_info', {}).get('end_date')}")
            
            # Show conferences that are:
            # 1. Active or Upcoming
            # 2. Have registration enabled
            # 3. Not past or archived
            if computed_status in ['active', 'upcoming'] and registration_enabled:
                available_conferences[conf_id] = conf_data
                print(f"  ✓ ADDED to available list")
            else:
                reasons = []
                if computed_status not in ['active', 'upcoming']:
                    reasons.append(f"status is '{computed_status}' (need 'active' or 'upcoming')")
                if not registration_enabled:
                    reasons.append("registration not enabled")
                print(f"  ✗ SKIPPED: {', '.join(reasons)}")
        
        print(f"DEBUG: Found {len(available_conferences)} available conferences:")
        for conf_id, conf in available_conferences.items():
            print(f"  - {conf_id}: {conf.get('basic_info', {}).get('name', 'Unknown')}")
        
        return render_template('user/registration.html', 
                             site_design=get_site_design(),
                             fees=fees,
                             conferences=available_conferences)
    except Exception as e:
        print(f"ERROR loading registration page: {e}")
        import traceback
        traceback.print_exc()
        flash('Error loading registration page.', 'error')
        return render_template('user/registration.html', 
                             site_design=get_site_design(),
                             fees={},
                             conferences={})

@app.route('/registration/register', methods=['POST'])
def registration_select():
    if not current_user.is_authenticated:
        # Store registration selection in session
        session['registration_type'] = request.form.get('registration_type')
        session['registration_period'] = request.form.get('registration_period')
        # Redirect to login with next parameter
        return redirect(url_for('login', next=url_for('registration_form')))
    
    # If user is already logged in, proceed to registration form
    return redirect(url_for('registration_form', 
                          type=request.form.get('registration_type'),
                          period=request.form.get('registration_period')))

# ── FX Rate API (used by front-end to show ZAR equivalent in confirmation modal) ──
@app.route('/api/fx-rate')
def api_fx_rate():
    """Return the current USD→ZAR exchange rate (cached for 1 hour)."""
    try:
        from services.exchange_rate_service import convert_usd_to_zar
        _, rate, is_live = convert_usd_to_zar(1.0, app.config.get('EXCHANGE_RATE_API_KEY', ''))
        return jsonify({'success': True, 'usd_to_zar': rate, 'live': is_live})
    except Exception as exc:
        return jsonify({'success': False, 'usd_to_zar': 18.5, 'live': False, 'error': str(exc)})

# Payment Routes for Yoco Integration
@app.route('/payment/create', methods=['POST'])
@login_required
def create_payment():
    """Create Yoco payment session for registration"""
    try:
        # Get registration data from request
        registration_data = request.get_json()
        
        if not registration_data:
            return jsonify({
                'success': False,
                'error': 'Invalid registration data'
            }), 400
        
        # Validate required fields
        required_fields = ['selected_period', 'selected_type', 'total_amount']
        for field in required_fields:
            if field not in registration_data:
                return jsonify({
                    'success': False,
                    'error': f'Missing required field: {field}'
                }), 400
        
        # Extract conference_id from request payload or session
        conference_id = registration_data.get('conference_id')
        pending_reg = session.get('pending_conference_registration', {}) or session.get('pending_registration', {})
        if not conference_id and pending_reg:
            conference_id = pending_reg.get('conference_id')

        if not conference_id:
            return jsonify({
                'success': False,
                'error': 'Conference ID is required for payment',
                'code': 'CONFERENCE_MISMATCH'
            }), 400

        # Cross-conference validation: check matching pending registration
        if pending_reg and pending_reg.get('conference_id') and pending_reg.get('conference_id') != conference_id:
            return jsonify({
                'success': False,
                'error': 'Conference ID mismatch between payment request and registration',
                'code': 'CONFERENCE_MISMATCH'
            }), 400

        # Get registration fees for this specific conference
        fees = get_registration_fees(conference_id)
        
        if not fees:
            return jsonify({
                'success': False,
                'error': 'Registration fees not configured for this conference'
            }), 500
        
        # Validate amount
        period = registration_data['selected_period']
        reg_type = registration_data['selected_type']
        expected_amount = fees.get(period, {}).get('fees', {}).get(reg_type, 0)
        
        # Add additional items if selected
        if fees.get('additional_items'):
            for item in ['extra_paper', 'workshop', 'banquet']:
                if registration_data.get(item, False):
                    item_data = fees['additional_items'].get(item, {})
                    if item_data.get('enabled', False):
                        expected_amount += item_data.get('fee', 0)
        
        if abs(float(registration_data['total_amount']) - expected_amount) > 0.01:
            return jsonify({
                'success': False,
                'error': 'Invalid amount calculation'
            }), 400
        
        # Prepare payment data
        payment_data = {
            'user_id': current_user.id,
            'full_name': current_user.full_name,
            'email': current_user.email,
            'phone': getattr(current_user, 'phone', ''),
            'total_amount': float(registration_data['total_amount']),
            'conference_name': 'Global Conferences Registration',
            'registration_type': reg_type,
            'registration_period': period,
            'additional_items': {
                'extra_paper': registration_data.get('extra_paper', False),
                'workshop': registration_data.get('workshop', False),
                'banquet': registration_data.get('banquet', False)
            }
        }
        
        # Create payment session
        payment_result = create_payment_session(payment_data)
        
        if payment_result['success']:
            # Store registration data in session for completion after payment
            session['pending_registration'] = {
                'registration_data': registration_data,
                'payment_data': payment_data,
                'transaction_reference': payment_result['transaction_reference'],
                'payment_id': payment_result.get('payment_id')
            }
            
            return jsonify({
                'success': True,
                'payment_url': payment_result['payment_url'],
                'transaction_reference': payment_result['transaction_reference']
            })
        else:
            return jsonify({
                'success': False,
                'error': payment_result.get('error', 'Payment initialization failed')
            }), 500
            
    except Exception as e:
        print(f"Payment creation error: {str(e)}")
        return jsonify({
            'success': False,
            'error': 'Internal server error'
        }), 500

@app.route('/payment/callback')
def payment_callback():
    """Handle payment callback from Yoco"""
    try:
        # Get all query parameters for debugging
        all_params = dict(request.args)
        print(f"Payment callback received with parameters: {all_params}")
        
        # Get payment parameters - Yoco may send different parameter names
        status = request.args.get('status')
        payment_id = request.args.get('payment_id') or request.args.get('id') or request.args.get('checkoutId')
        transaction_ref = request.args.get('reference') or request.args.get('metadata.reference')
        
        print(f"Parsed - Status: {status}, Payment ID: {payment_id}, Ref: {transaction_ref}")
        
        # Check if we have pending registration data (conference or regular)
        pending_registration = session.get('pending_conference_registration') or session.get('pending_registration')
        is_conference_registration = 'pending_conference_registration' in session
        
        if not pending_registration:
            flash('Payment session expired. Please try again.', 'error')
            if is_conference_registration:
                conference_id = session.get('pending_conference_registration', {}).get('conference_id')
                if conference_id:
                    return redirect(url_for('conference_registration', conference_id=conference_id))
            return redirect(url_for('registration'))
        
        # If we have a payment_id but no status, assume success and verify
        # This handles the case where Yoco redirects to successUrl without status parameter
        should_verify = False
        if payment_id:
            should_verify = True
        elif status == 'success':
            # Demo mode or explicit success
            payment_id = payment_id or pending_registration.get('payment_data', {}).get('checkout_id')
            should_verify = True
        
        if should_verify and payment_id:
            print(f"Verifying payment with ID: {payment_id}")
            # Verify payment with Yoco
            verification_result = verify_payment(payment_id)
            
            print(f"Verification result: {verification_result}")
            
            if verification_result['success'] and verification_result.get('status') == 'paid':
                # Payment successful
                registration_data = pending_registration['registration_data']
                payment_data = pending_registration['payment_data']
                
                registration_record = {}
                registration_id_for_email = None

                # Preferred path for conference flow: update existing registration created before payment
                if is_conference_registration and pending_registration.get('registration_id'):
                    registration_id_for_email = pending_registration.get('registration_id')
                    registration_ref = db.reference(f'registrations/{registration_id_for_email}')
                    existing_registration = registration_ref.get()

                    if existing_registration and existing_registration.get('user_id') == current_user.id:
                        registration_ref.update({
                            'payment_status': 'paid',
                            'payment_method': 'yoco',
                            'payment_id': payment_id,
                            'transaction_reference': transaction_ref or verification_result.get('reference'),
                            'payment_date': datetime.now().isoformat(),
                            'payment_unlocked': True,
                            'workflow_status': 'paid',
                            'updated_at': datetime.now().isoformat()
                        })
                        registration_record = registration_ref.get() or {}
                    else:
                        # Fallback to legacy behavior if saved registration cannot be found
                        registration_id_for_email = None

                # Legacy fallback: create a new registration record
                if not registration_id_for_email:
                    registration_record = {
                        'user_id': current_user.id,
                        'full_name': current_user.full_name,
                        'email': current_user.email,
                        'registration_type': registration_data.get('registration_type') or registration_data.get('selected_type'),
                        'registration_period': registration_data.get('registration_period') or registration_data.get('selected_period'),
                        'total_amount': float(registration_data['total_amount']),
                        'extra_paper': registration_data.get('extra_paper', False),
                        'workshop': registration_data.get('workshop', False),
                        'banquet': registration_data.get('banquet', False),
                        'payment_status': 'paid',
                        'payment_method': 'yoco',
                        'payment_id': payment_id,
                        'transaction_reference': transaction_ref or verification_result.get('reference'),
                        'payment_date': datetime.now().isoformat(),
                        'submission_date': datetime.now().isoformat(),
                        'created_at': datetime.now().isoformat(),
                        'updated_at': datetime.now().isoformat()
                    }

                    if is_conference_registration:
                        conference_id = pending_registration.get('conference_id')
                        conference = get_conference_data(conference_id) if conference_id else None
                        registration_record.update({
                            'conference_id': conference_id,
                            'conference_code': conference.get('conference_code', '') if conference else '',
                            'conference_name': conference.get('basic_info', {}).get('name', '') if conference else '',
                            'institution': registration_data.get('institution', ''),
                            'country': registration_data.get('country', '')
                        })

                    registrations_ref = db.reference('registrations')
                    new_registration = registrations_ref.push(registration_record)
                    registration_id_for_email = new_registration.key

                # Ensure user registration index exists for conference registrations
                if is_conference_registration:
                    conference_id = pending_registration.get('conference_id')
                    user_registrations_ref = db.reference(f'user_registrations/{current_user.id}')
                    existing_user_regs = user_registrations_ref.get() or {}
                    already_indexed = any(
                        reg and reg.get('registration_id') == registration_id_for_email
                        for reg in existing_user_regs.values()
                    )

                    if not already_indexed:
                        user_registrations_ref.push({
                            'conference_id': conference_id,
                            'registration_id': registration_id_for_email,
                            'conference_name': registration_record.get('conference_name', 'Unknown Conference'),
                            'status': 'paid',
                            'created_at': datetime.now().isoformat()
                        })
                
                # Clear session
                if is_conference_registration:
                    session.pop('pending_conference_registration', None)
                else:
                    session.pop('pending_registration', None)
                
                # Send confirmation email
                try:
                    if is_conference_registration:
                        send_registration_confirmation_email(
                            registration_record.get('email', current_user.email),
                            registration_record.get('conference_name', 'Conference'),
                            registration_id_for_email,
                            registration_record.get('conference_code', ''),
                            registration_record.get('full_name', 'Participant')
                        )
                    else:
                        send_registration_confirmation_email(registration_record, registration_id_for_email)
                except Exception as email_error:
                    print(f"Email sending failed: {email_error}")
                
                flash('Registration completed successfully! Payment has been processed.', 'success')
                
                # Redirect to appropriate page
                if is_conference_registration:
                    conference_id = pending_registration.get('conference_id')
                    return redirect(url_for('conference_details', conference_id=conference_id))
                else:
                    return redirect(url_for('dashboard'))
            else:
                error_msg = verification_result.get('error', 'Payment verification failed')
                print(f"Payment verification failed: {error_msg}")
                flash(f'Payment verification failed: {error_msg}. Please contact support.', 'error')
        else:
            print("No payment ID found or status indicates failure")
            flash('Payment was not successful. Please try again.', 'error')
        
        # Redirect based on registration type
        if is_conference_registration:
            conference_id = pending_registration.get('conference_id')
            if conference_id:
                return redirect(url_for('conference_registration', conference_id=conference_id))
        return redirect(url_for('registration'))
        
    except Exception as e:
        print(f"Payment callback error: {str(e)}")
        import traceback
        traceback.print_exc()
        flash('An error occurred processing your payment. Please contact support.', 'error')
        # Try to redirect to appropriate page
        if session.get('pending_conference_registration'):
            conference_id = session.get('pending_conference_registration', {}).get('conference_id')
            if conference_id:
                return redirect(url_for('conference_registration', conference_id=conference_id))
        return redirect(url_for('registration'))

@app.route('/payment/cancelled')
def payment_cancelled():
    """Handle payment cancellation"""
    # Clear any pending registration (conference or regular)
    conference_id = None
    if 'pending_conference_registration' in session:
        conference_id = session.get('pending_conference_registration', {}).get('conference_id')
        session.pop('pending_conference_registration', None)
    session.pop('pending_registration', None)
    
    flash('Payment was cancelled. You can try again at any time.', 'info')
    
    # Redirect to appropriate page
    if conference_id:
        return redirect(url_for('conference_registration', conference_id=conference_id))
    return redirect(url_for('registration'))

@app.route('/payment/webhook', methods=['POST'])
def payment_webhook():
    """Handle Yoco webhook notifications"""
    try:
        # Get signature from headers
        signature = request.headers.get('X-Yoco-Signature', '')
        payload = request.get_data(as_text=True)
        
        # Process webhook
        webhook_result = process_payment_webhook(payload, signature)
        
        if webhook_result['success']:
            payment_data = webhook_result
            
            # Find and update registration if needed
            if payment_data.get('status') == 'paid':
                # Look for registration with this transaction reference
                registrations_ref = db.reference('registrations')
                registrations = registrations_ref.get() or {}
                
                for reg_id, reg_data in registrations.items():
                    if (reg_data and 
                        reg_data.get('transaction_reference') == payment_data.get('reference') and
                        reg_data.get('payment_status') != 'paid'):
                        
                        # Update registration status
                        registrations_ref.child(reg_id).update({
                            'payment_status': 'paid',
                            'payment_date': payment_data.get('payment_date', datetime.now().isoformat()),
                            'updated_at': datetime.now().isoformat()
                        })
                        
                        print(f"Registration {reg_id} updated via webhook")
                        break
            
            return jsonify({'status': 'success'}), 200
        else:
            print(f"Webhook validation failed: {webhook_result.get('error')}")
            return jsonify({'status': 'error', 'message': 'Invalid webhook'}), 400
            
    except Exception as e:
        print(f"Webhook processing error: {str(e)}")
        return jsonify({'status': 'error', 'message': 'Webhook processing failed'}), 500

@app.route('/payment/demo')
def payment_demo():
    """Demo payment page for testing the payment flow"""
    transaction_ref = request.args.get('ref', 'demo_transaction')
    
    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>Demo Payment Gateway</title>
        <style>
            body {{ font-family: Arial, sans-serif; max-width: 600px; margin: 50px auto; padding: 20px; }}
            .payment-box {{ border: 2px solid #10b981; border-radius: 10px; padding: 30px; text-align: center; }}
            .btn {{ background: #10b981; color: white; padding: 15px 30px; border: none; border-radius: 5px; font-size: 16px; cursor: pointer; margin: 10px; }}
            .btn:hover {{ background: #059669; }}
            .btn-cancel {{ background: #ef4444; }}
            .btn-cancel:hover {{ background: #dc2626; }}
        </style>
    </head>
    <body>
        <div class="payment-box">
            <h2>🏦 Demo Payment Gateway</h2>
            <p><strong>Transaction Reference:</strong> {transaction_ref}</p>
            <p>This is a demo payment page for testing purposes.</p>
            <p>Choose your test outcome:</p>
            
            <button class="btn" onclick="window.location.href='/payment/callback?status=success&payment_id=demo_success_{transaction_ref}&reference={transaction_ref}'">
                ✅ Simulate Successful Payment
            </button>
            
            <button class="btn btn-cancel" onclick="window.location.href='/payment/callback?status=failed&payment_id=demo_failed_{transaction_ref}&reference={transaction_ref}'">
                ❌ Simulate Failed Payment
            </button>
            
            <button class="btn btn-cancel" onclick="window.location.href='/payment/cancelled'">
                🚫 Cancel Payment
            </button>
        </div>
    </body>
    </html>
    """

@app.route('/schedule')
def schedule():
    schedule_ref = db.reference('schedule')
    schedule = schedule_ref.get()
    programme_ref = db.reference('schedule_programme')
    programme = programme_ref.get() or {}
    return render_template('user/conference/schedule.html', schedule=schedule, programme=programme, site_design=get_site_design())

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            flash('You need administrator privileges to access this page.', 'error')
            return redirect(url_for('home'))
        return f(*args, **kwargs)
    return decorated_function

@app.route('/admin/dashboard')
@login_required
@admin_required
def admin_dashboard():
    try:
        # Get all users
        users_ref = db.reference('users')
        users = users_ref.get() or {}
        
        # Get all conferences
        conferences = get_all_conferences()
        
        # Get all registrations across all conferences
        all_registrations = {}
        total_registrations = 0
        pending_registrations = 0
        
        for conf_id, conf_data in conferences.items():
            if conf_data:
                reg_ref = db.reference(f'conferences/{conf_id}/registrations')
                conf_registrations = reg_ref.get() or {}
                all_registrations.update(conf_registrations)
                total_registrations += len(conf_registrations)
                pending_registrations += sum(1 for reg in conf_registrations.values() 
                                           if reg and reg.get('payment_status') == 'pending')
        
        # Also get registrations from the main registrations node
        main_registrations_ref = db.reference('registrations')
        main_registrations = main_registrations_ref.get() or {}
        
        # Calculate revenue from all registrations (both conference-specific and main)
        total_revenue = 0
        pending_payments = 0
        received_payments = 0
        
        # Process conference registrations
        for reg_id, reg in all_registrations.items():
            if reg:
                amount = float(reg.get('total_amount', 0) or 0)
                payment_status = reg.get('payment_status', 'pending').lower()
                if payment_status == 'approved':
                    received_payments += amount
                elif payment_status == 'pending':
                    pending_payments += amount
                total_revenue += amount
        
        # Process main registrations
        for reg_id, reg in main_registrations.items():
            if reg:
                amount = float(reg.get('total_amount', 0) or 0)
                payment_status = reg.get('payment_status', 'pending').lower()
                if payment_status == 'approved':
                    received_payments += amount
                elif payment_status == 'pending':
                    pending_payments += amount
                # Only add to total if not already counted in conference registrations
                if reg_id not in all_registrations:
                    total_revenue += amount
                    total_registrations += 1
                    if payment_status == 'pending':
                        pending_registrations += 1
        
        # Try to get Yoco payments for additional revenue data
        yoco_revenue = {'total_revenue': 0, 'pending': 0, 'received': 0}
        try:
            yoco_result = get_yoco_payments(limit=100, status_filter=['approved', 'pending'])
            if yoco_result.get('success'):
                yoco_summary = yoco_result.get('summary', {})
                yoco_revenue = {
                    'total_revenue': yoco_summary.get('total_revenue', 0),
                    'approved_count': yoco_summary.get('approved_count', 0),
                    'pending_count': yoco_summary.get('pending_count', 0)
                }
        except Exception as yoco_err:
            print(f"Note: Could not fetch Yoco payments: {yoco_err}")
        
        # Get all submissions (both legacy/global papers and conference-scoped ones)
        submissions = {}
        
        # 1. Legacy/global paper submissions
        papers = db.reference('papers').get() or {}
        for paper_id, paper in papers.items():
            if paper:
                submissions[f'global::{paper_id}'] = paper
                
        # 2. Conference-scoped submissions
        for conf_id, conf_data in conferences.items():
            if conf_data:
                conf_papers = conf_data.get('paper_submissions', {}) or {}
                for paper_id, paper in conf_papers.items():
                    if paper:
                        submissions[f'{conf_id}::{paper_id}'] = paper
        
        # Calculate accepted submissions
        accepted_submissions = sum(
            1 for sub in submissions.values() 
            if sub and sub.get('status', '').lower() in ['accepted', 'approved']
        )
        
        # Calculate stats
        stats = {
            'total_users': len(users) if users else 0,
            'total_conferences': len(conferences) if conferences else 0,
            'active_conferences': sum(1 for conf in conferences.values() 
                                    if conf and conf.get('basic_info', {}).get('status') == 'active'),
            'total_registrations': total_registrations,
            'total_submissions': len(submissions),
            'pending_registrations': pending_registrations,
            'pending_submissions': sum(1 for sub in submissions.values() if sub and sub.get('status', '').lower() == 'pending'),
            'accepted_submissions': accepted_submissions,
            'total_admins': sum(1 for user in users.values() if user and user.get('is_admin')),
            'total_regular_users': sum(1 for user in users.values() if user and not user.get('is_admin')),
            # Revenue stats
            'total_revenue': round(total_revenue, 2),
            'pending_payments': round(pending_payments, 2),
            'received_payments': round(received_payments, 2),
            # Yoco-specific stats
            'yoco_revenue': round(yoco_revenue.get('total_revenue', 0), 2),
            'yoco_approved_count': yoco_revenue.get('approved_count', 0),
            'yoco_pending_count': yoco_revenue.get('pending_count', 0)
        }
        
        # Get recent registrations and users (last 5)
        recent_registrations = {}
        recent_users = {}
        
        # Combine all registrations for recent list
        combined_registrations = {**all_registrations, **main_registrations}
        
        if combined_registrations:
            # Sort registrations by created_at date
            sorted_registrations = sorted(
                [(k, v) for k, v in combined_registrations.items() if v and (v.get('created_at') or v.get('submission_date'))],
                key=lambda x: x[1].get('created_at', x[1].get('submission_date', '')),
                reverse=True
            )
            # Get first 5 items
            recent_registrations = dict(sorted_registrations[:5])
            
        if users:
            # Sort users by created_at date
            sorted_users = sorted(
                [(k, v) for k, v in users.items() if v and v.get('created_at')],
                key=lambda x: x[1].get('created_at', ''),
                reverse=True
            )
            # Get first 5 items
            recent_users = dict(sorted_users[:5])
        
        return render_template('admin/dashboard.html', 
                             users=recent_users, 
                             registrations=recent_registrations,
                             stats=stats,
                             conferences=conferences,
                             site_design=get_site_design())
    except Exception as e:
        flash(f'Error loading admin dashboard: {str(e)}', 'error')
        return render_template('admin/dashboard.html', 
                             users={}, 
                             registrations={},
                             stats={
                                'total_users': 0,
                                'total_conferences': 0,
                                'active_conferences': 0,
                                'total_registrations': 0,
                                'total_submissions': 0,
                                'pending_registrations': 0,
                                'pending_submissions': 0,
                                'accepted_submissions': 0,
                                'total_admins': 0,
                                'total_regular_users': 0,
                                'total_revenue': 0,
                                'pending_payments': 0,
                                'received_payments': 0,
                                'yoco_revenue': 0,
                                'yoco_approved_count': 0,
                                'yoco_pending_count': 0
                             },
                             conferences={},
                             site_design=get_site_design())

@app.route('/admin/users')
@login_required
@admin_required
def admin_users():
    try:
        users_ref = db.reference('users')
        users = users_ref.get()
        return render_template('admin/users.html', users=users or {})
    except Exception as e:
        flash(f'Error loading users: {str(e)}', 'error')
        return render_template('admin/users.html', users={})

@app.route('/admin/toggle-admin/<user_id>', methods=['POST'])
@login_required
@admin_required
def toggle_admin(user_id):
    try:
        user_ref = db.reference(f'users/{user_id}')
        user_data = user_ref.get()
        if user_data:
            user_data['is_admin'] = not user_data.get('is_admin', False)
            user_ref.update({'is_admin': user_data['is_admin']})
            flash("Admin status updated successfully.", 'success')
        return redirect(url_for('admin_users'))
    except Exception as e:
        flash(f'Error updating admin status: {str(e)}', 'error')
        return redirect(url_for('admin_users'))

def create_admin_user():
    try:
        admin_email = Config.ADMIN_EMAIL
        admin_password = Config.ADMIN_PASSWORD
        admin_name = "Conference Admin"

        if not admin_password:
            logger.error("ADMIN_PASSWORD not set in environment variables")
            return False

        # Try to get existing admin user
        try:
            user = auth.get_user_by_email(admin_email)
            # Update existing admin's password
            auth.update_user(
                user.uid,
                password=admin_password
            )
            logger.info("Admin password updated successfully")
        except auth.UserNotFoundError:
            # Create new admin user if doesn't exist
            user = auth.create_user(
                email=admin_email,
                password=admin_password,
                display_name=admin_name
            )
            logger.info("New admin user created successfully")

        # Update or create admin data in Realtime Database
        ref = db.reference('users')
        ref.child(user.uid).update({
            'email': admin_email,
            'full_name': admin_name,
            'created_at': datetime.now().isoformat(),
            'is_admin': True,
            'updated_at': datetime.now().isoformat()
        })

        logger.info(f"Admin user configuration complete for {admin_email}")
        return True
    except Exception as e:
        logger.error(f"Error configuring admin user: {str(e)}")
        return False

def create_second_admin_user():
    try:
        admin_email = Config.ADMIN_EMAIL
        admin_password = Config.ADMIN_PASSWORD
        admin_name = "Secondary Admin"

        if not admin_password:
            logger.error("ADMIN_PASSWORD not set in environment variables")
            return False

        # Try to get existing user by email
        try:
            user = auth.get_user_by_email(admin_email)
            # Update existing user's password
            auth.update_user(
                user.uid,
                password=admin_password
            )
            logger.info("Second admin password updated successfully")
        except auth.UserNotFoundError:
            # Create new admin user if doesn't exist
            user = auth.create_user(
                email=admin_email,
                password=admin_password,
                display_name=admin_name
            )
            logger.info("New second admin user created successfully")

        # Update or create admin data in Realtime Database
        ref = db.reference('users')
        ref.child(user.uid).update({
            'email': admin_email,
            'full_name': admin_name,
            'created_at': datetime.now().isoformat(),
            'is_admin': True,
            'updated_at': datetime.now().isoformat()
        })

        logger.info(f"Second admin user configuration complete for {admin_email}")
        return True
    except Exception as e:
        logger.error(f"Error configuring second admin user: {str(e)}")
        return False

@app.route('/setup-second-admin')
def setup_second_admin():
    success = create_second_admin_user()
    if success:
        return "Second admin user created/updated successfully! Check server logs for details."
    else:
        return "Error creating second admin user. Check server logs for details."

@app.route('/admin/venue', methods=['GET', 'POST'])
@app.route('/admin/venue/', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_venue():
    if request.method == 'POST':
        try:
            import re
            import urllib.parse

            map_url_raw = request.form.get('map_url', '').strip()
            # Extract URL if whole <iframe> code was pasted
            if '<iframe' in map_url_raw.lower():
                iframe_match = re.search(r'src=["\']([^"\']+)["\']', map_url_raw, re.IGNORECASE)
                if iframe_match:
                    map_url_raw = iframe_match.group(1).strip()

            # Get and validate form data
            venue_data = {
                'page_title': request.form.get('page_title', '').strip() or 'Conference Venue',
                'page_subtitle': request.form.get('page_subtitle', '').strip() or 'Join us at our carefully selected venue for an enriching conference experience',
                'name': request.form.get('name', '').strip(),
                'address': request.form.get('address', '').strip(),
                'city': request.form.get('city', '').strip(),
                'country': request.form.get('country', '').strip(),
                'postal_code': request.form.get('postal_code', '').strip(),
                'phone': request.form.get('phone', '').strip(),
                'email': request.form.get('email', '').strip(),
                'map_url': map_url_raw
            }
            
            # Validate required fields
            required_fields = ['name', 'address', 'city', 'country', 'postal_code', 'phone', 'email']
            missing_fields = [field for field in required_fields if not venue_data.get(field)]
            
            if missing_fields:
                flash(f'Missing required fields: {", ".join(missing_fields)}', 'danger')
                return redirect(url_for('admin_venue'))
            
            # Validate email format
            if '@' not in venue_data['email']:
                flash('Invalid email format', 'danger')
                return redirect(url_for('admin_venue'))
            
            # Generate fallback map URL if not provided
            if not venue_data['map_url']:
                address_query = urllib.parse.quote(f"{venue_data['address']}, {venue_data['city']}, {venue_data['country']}")
                venue_data['map_url'] = f"https://maps.google.com/maps?q={address_query}&output=embed"
            
            # Update venue details in Firebase
            venue_ref = db.reference('venue_details')
            venue_ref.set(venue_data)
            
            flash('Venue details updated successfully', 'success')
            return redirect(url_for('admin_venue'))
            
        except Exception as e:
            print(f"Error updating venue details: {str(e)}")
            flash(f'Error updating venue details: {str(e)}', 'danger')
            return redirect(url_for('admin_venue'))
    
    try:
        # Get current venue details
        venue_ref = db.reference('venue_details')
        venue_details = venue_ref.get()
        
        return render_template('admin/admin_venue.html', 
                             site_design=get_site_design(), 
                             venue_details=venue_details)
    except Exception as e:
        print(f"Error loading venue details: {str(e)}")
        flash(f'Error loading venue details: {str(e)}', 'danger')
        return render_template('admin/admin_venue.html', 
                             site_design=get_site_design(), 
                             venue_details=None)

@app.route('/admin/registration-fees', methods=['GET', 'POST'])
@app.route('/admin/conferences/<conference_id>/registration-fees', methods=['GET', 'POST'])
@admin_required
def admin_registration_fees(conference_id=None):
    # If no conference_id supplied in URL, try to pick active/first conference or redirect to conference manager
    all_conferences = get_all_conferences()
    if not conference_id:
        if all_conferences:
            # Pick active or first conference
            active_conf = next((cid for cid, cdata in all_conferences.items() if cdata and cdata.get('basic_info', {}).get('status') == 'active'), None)
            conference_id = active_conf or list(all_conferences.keys())[0]
        else:
            flash('No conferences found. Please create a conference first.', 'warning')
            return redirect(url_for('admin_conferences'))

    conference_data = get_conference_data(conference_id)
    if not conference_data:
        flash(f'Conference {conference_id} not found.', 'danger')
        return redirect(url_for('admin_conferences'))

    if request.method == 'POST':
        try:
            print(f"Form data received for conference {conference_id}:", request.form)
            
            # Get currency settings
            currency_code = request.form.get('currency_code', 'ZAR')
            custom_currency_symbol = request.form.get('custom_currency_symbol') if currency_code == 'custom' else None
            
            currency = {
                'code': currency_code,
                'symbol': custom_currency_symbol if currency_code == 'custom' else {
                    'ZAR': 'R',
                    'USD': '$',
                    'EUR': '€',
                    'GBP': '£',
                    'AUD': 'A$'
                }.get(currency_code, 'R')
            }
            
            def get_float(key, default=0):
                value = request.form.get(key)
                try:
                    return float(value) if value and value.strip() else default
                except (ValueError, TypeError):
                    return default
            
            def get_int(key, default=0):
                value = request.form.get(key)
                try:
                    return int(value) if value and value.strip() else default
                except (ValueError, TypeError):
                    return default
            
            payment_details = {
                'bank_name': request.form.get('bank_name', '').strip(),
                'account_name': request.form.get('account_name', '').strip(),
                'account_number': request.form.get('account_number', '').strip(),
                'account_type': request.form.get('account_type', '').strip(),
                'branch_code': request.form.get('branch_code', '').strip(),
                'swift_code': request.form.get('swift_code', '').strip(),
                'bank_address': request.form.get('bank_address', '').strip(),
                'reference_format': request.form.get('reference_format', '').strip(),
                'finance_email': request.form.get('finance_email', '').strip(),
                'special_instructions': request.form.get('special_instructions', '').strip()
            }
            
            registration_fees = {
                'currency': currency,
                'early_bird': {
                    'enabled': request.form.get('early_bird_enabled') == 'on',
                    'deadline': request.form.get('early_bird_deadline', ''),
                    'seats': {
                        'total': get_int('early_bird_total_seats', 100),
                        'remaining': get_int('early_bird_remaining_seats', 100),
                        'show_remaining': request.form.get('show_remaining_seats') == 'on'
                    },
                    'fees': {
                        'student_author': get_float('early_bird_student'),
                        'regular_author': get_float('early_bird_regular'),
                        'physical_delegate': get_float('early_bird_physical'),
                        'listener': get_float('early_bird_listener')
                    },
                    'benefits': [b for b in request.form.getlist('early_bird_benefits[]') if b and b.strip()]
                } if request.form.get('early_bird_enabled') == 'on' else None,
                'regular': {
                    'deadline': request.form.get('regular_deadline', ''),
                    'fees': {
                        'student_author': get_float('regular_student'),
                        'regular_author': get_float('regular_regular'),
                        'physical_delegate': get_float('regular_physical'),
                        'listener': get_float('regular_listener')
                    },
                    'benefits': [b for b in request.form.getlist('regular_benefits[]') if b and b.strip()]
                },
                'late': {
                    'deadline': request.form.get('late_deadline', ''),
                    'fees': {
                        'student_author': get_float('late_student'),
                        'regular_author': get_float('late_regular'),
                        'physical_delegate': get_float('late_physical'),
                        'listener': get_float('late_listener')
                    },
                    'benefits': [b for b in request.form.getlist('late_benefits[]') if b and b.strip()]
                },
                'additional_items': {
                    'extra_paper': {
                        'enabled': request.form.get('extra_paper_enabled') == 'on',
                        'fee': get_float('extra_paper_fee'),
                        'description': request.form.get('extra_paper_description', '').strip()
                    },
                    'workshop': {
                        'enabled': request.form.get('workshop_enabled') == 'on',
                        'fee': get_float('workshop_fee'),
                        'description': request.form.get('workshop_description', '').strip()
                    },
                    'banquet': {
                        'enabled': request.form.get('banquet_enabled') == 'on',
                        'fee': get_float('banquet_fee'),
                        'description': request.form.get('banquet_description', '').strip(),
                        'virtual_eligible': request.form.get('banquet_virtual_eligible') == 'on'
                    }
                },
                'payment_details': payment_details
            }
            
            # Save to conference specific node in Firebase
            db.reference(f'conferences/{conference_id}/registration_fees').set(registration_fees)
            
            # Also update global_settings/payment_details if global defaults aren't set yet
            if any(payment_details.values()):
                db.reference('global_settings/payment_details').set(payment_details)
                
            flash(f'Registration fees for "{conference_data.get("basic_info", {}).get("name", conference_id)}" updated successfully', 'success')
            return redirect(url_for('admin_registration_fees', conference_id=conference_id))
            
        except Exception as e:
            import traceback
            traceback.print_exc()
            flash(f'Error updating registration fees: {str(e)}', 'danger')
            return redirect(url_for('admin_registration_fees', conference_id=conference_id))
    
    try:
        # Load fees for this conference; if empty, pre-fill from global defaults / root node
        conf_fees_ref = db.reference(f'conferences/{conference_id}/registration_fees')
        current_fees = conf_fees_ref.get()
        
        if not current_fees:
            # Pre-fill with sensible defaults or root fees
            current_fees = get_registration_fees(conference_id=None)
        
        return render_template('admin/admin_registration_fees.html', 
                             site_design=get_site_design(), 
                             fees=current_fees,
                             conference=conference_data,
                             conference_id=conference_id,
                             all_conferences=all_conferences)
    except Exception as e:
        import traceback
        traceback.print_exc()
        flash(f'Error loading registration fees: {str(e)}', 'danger')
        return render_template('admin/admin_registration_fees.html', 
                             site_design=get_site_design(), 
                             fees={},
                             conference=conference_data,
                             conference_id=conference_id,
                             all_conferences=all_conferences)

@app.route('/admin/downloads', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_downloads():
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file selected', 'error')
            return redirect(request.url)
            
        file = request.files['file']
        if file.filename == '':
            flash('No file selected', 'error')
            return redirect(request.url)
            
        if file and allowed_file(file.filename):
            try:
                # Create upload folder if it doesn't exist
                os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
                
                # Secure the filename and generate unique name
                filename = secure_filename(file.filename)
                unique_filename = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{filename}"
                file_path = os.path.join(app.config['UPLOAD_FOLDER'], unique_filename)
                
                # Save file locally
                file.save(file_path)
                
                # Also upload to Firebase Storage for reliable cross-device access
                firebase_url = ''
                try:
                    bucket = storage.bucket()
                    blob = bucket.blob(f"downloads/{unique_filename}")
                    blob.upload_from_filename(file_path, content_type=file.content_type if hasattr(file, 'content_type') else None)
                    blob.make_public()
                    firebase_url = blob.public_url
                    print(f"Uploaded download to Firebase Storage: {firebase_url}")
                except Exception as fb_err:
                    print(f"Warning: could not upload download to Firebase Storage: {fb_err}")
                
                # Get file size
                file_size = os.path.getsize(file_path)
                file_size_str = f"{file_size/1024:.1f} KB" if file_size < 1024*1024 else f"{file_size/(1024*1024):.1f} MB"
                
                # Determine the target collection based on category
                category = request.form.get('category', 'general')
                if category == 'conference_proceedings':
                    # Store in conference_proceedings collection
                    collection_ref = db.reference('conference_proceedings')
                    file_type = filename.rsplit('.', 1)[1].lower()
                    
                    # Determine format based on file type
                    if file_type in ['tex', 'latex']:
                        format_type = 'LaTeX'
                    elif file_type in ['doc', 'docx']:
                        format_type = 'Microsoft Word'
                    elif file_type == 'zip':
                        format_type = 'Archive'
                    else:
                        format_type = 'General'
                    
                    new_item = {
                        'title': request.form.get('title'),
                        'description': request.form.get('description'),
                        'file_type': file_type,
                        'format': format_type,
                        'file_size': file_size_str,
                        'file_url': f"/static/uploads/documents/{unique_filename}",
                        'firebase_url': firebase_url,
                        'updated_at': datetime.now().isoformat(),
                        'uploaded_by': current_user.email
                    }
                else:
                    # Store in downloads collection
                    collection_ref = db.reference('downloads')
                    new_item = {
                        'title': request.form.get('title'),
                        'description': request.form.get('description'),
                        'category': category,
                        'version': request.form.get('version', ''),
                        'external_url': request.form.get('external_url', ''),
                        'file_url': f"/static/uploads/documents/{unique_filename}",
                        'firebase_url': firebase_url,
                        'file_type': filename.rsplit('.', 1)[1].lower(),
                        'file_size': file_size_str,
                        'uploaded_at': datetime.now().isoformat(),
                        'type': request.form.get('type', 'pdf'),
                        'uploaded_by': current_user.email
                    }
                
                collection_ref.push(new_item)
                
                flash('Document uploaded successfully!', 'success')
                return redirect(url_for('admin_downloads'))
                
            except Exception as e:
                flash(f'Error uploading file: {str(e)}', 'error')
                return redirect(request.url)
        else:
            flash('Invalid file type. Please upload PDF, DOC, DOCX, TEX, ZIP, XLS, XLSX, PPT, or PPTX files.', 'error')
            return redirect(request.url)
    
    # Get all downloads for display
    downloads_ref = db.reference('downloads')
    downloads = downloads_ref.get() or {}
    
    # Also get conference proceedings for display
    proceedings_ref = db.reference('conference_proceedings')
    proceedings = proceedings_ref.get() or {}
    
    return render_template('admin/downloads.html', 
                         site_design=get_site_design(), 
                         downloads=downloads,
                         proceedings=proceedings)

@app.route('/admin/downloads/delete/<download_id>', methods=['POST'])
@login_required
@admin_required
def delete_download(download_id):
    try:
        # Check if it's a conference proceeding or regular download
        proceedings_ref = db.reference(f'conference_proceedings/{download_id}')
        proceeding = proceedings_ref.get()
        
        if proceeding:
            # Delete conference proceeding
            file_path = os.path.join(app.root_path, proceeding['file_url'].lstrip('/'))
            if os.path.exists(file_path):
                os.remove(file_path)
            
            # Delete from Firebase
            proceedings_ref.delete()
            flash('Conference proceeding deleted successfully!', 'success')
        else:
            # Check regular downloads
            downloads_ref = db.reference(f'downloads/{download_id}')
            download = downloads_ref.get()
            
            if download:
                # Delete file from storage
                file_path = os.path.join(app.root_path, download['file_url'].lstrip('/'))
                if os.path.exists(file_path):
                    os.remove(file_path)
                
                # Delete from Firebase
                downloads_ref.delete()
                
                flash('Download deleted successfully!', 'success')
            else:
                flash('Download not found', 'error')
            
    except Exception as e:
        flash(f'Error deleting download: {str(e)}', 'error')
        
    return redirect(url_for('admin_downloads'))

@app.route('/admin/registrations')
@login_required
@admin_required
def admin_registrations():
    try:
        # Get registrations from Firebase
        registrations_ref = db.reference('registrations')
        registrations_data = registrations_ref.get()

        # Get all conferences for association lookup
        conferences = get_all_conferences()

        # Convert to list and add the Firebase key as _id
        registrations = []
        if registrations_data:
            for key, reg in registrations_data.items():
                reg['_id'] = key  # Add Firebase key as _id
                # Ensure all required fields exist with defaults
                reg.setdefault('submission_date', '')
                reg.setdefault('full_name', '')
                reg.setdefault('email', '')
                reg.setdefault('institution', '')
                reg.setdefault('registration_type', '')
                reg.setdefault('registration_period', '')
                reg.setdefault('total_amount', 0)
                reg.setdefault('payment_status', 'pending')
                reg.setdefault('workshop', False)
                reg.setdefault('banquet', False)
                reg.setdefault('extra_paper', False)

                # Add conference association information
                conference_id = reg.get('conference_id', '')
                conference_code = reg.get('conference_code', '')
                conference_name = reg.get('conference_name', '')

                # Look up conference details if conference_id exists
                if conference_id and conference_id in conferences:
                    conference_data = conferences[conference_id]
                    reg['conference_info'] = {
                        'id': conference_id,
                        'name': conference_data.get('basic_info', {}).get('name', 'Unknown'),
                        'year': conference_data.get('basic_info', {}).get('year', ''),
                        'code': conference_code or conference_data.get('conference_code', ''),
                        'status': conference_data.get('basic_info', {}).get('status', 'unknown')
                    }
                else:
                    # For legacy registrations or missing conference data
                    reg['conference_info'] = {
                        'id': conference_id,
                        'name': conference_name or 'Legacy Conference',
                        'year': '',
                        'code': conference_code or '',
                        'status': 'legacy'
                    }

                registrations.append(reg)

            # Sort by submission date (newest first)
            registrations.sort(key=lambda x: x.get('submission_date', ''), reverse=True)

        return render_template('admin/manage_registrations.html',
                            registrations=registrations,
                            conferences=get_all_conferences(),
                            site_design=get_site_design())

    except Exception as e:
        print(f"Error loading registrations: {str(e)}")
        flash(f'Error loading registrations: {str(e)}', 'danger')
        return render_template('admin/manage_registrations.html',
                            registrations=[],
                            conferences={},
                            site_design=get_site_design())

@app.route('/admin/registrations/export')
@login_required
@admin_required
def export_registrations():
    """Export all registrations with conference information"""
    try:
        # Get registrations from Firebase
        registrations_ref = db.reference('registrations')
        registrations_data = registrations_ref.get()

        # Get all conferences for association lookup
        conferences = get_all_conferences()

        # Convert to list with conference info
        registrations = []
        if registrations_data:
            for key, reg in registrations_data.items():
                reg['_id'] = key  # Add Firebase key as _id
                # Ensure all required fields exist with defaults
                reg.setdefault('submission_date', '')
                reg.setdefault('full_name', '')
                reg.setdefault('email', '')
                reg.setdefault('institution', '')
                reg.setdefault('registration_type', '')
                reg.setdefault('registration_period', '')
                reg.setdefault('total_amount', 0)
                reg.setdefault('payment_status', 'pending')
                reg.setdefault('workshop', False)
                reg.setdefault('banquet', False)
                reg.setdefault('extra_paper', False)

                # Add conference association information
                conference_id = reg.get('conference_id', '')
                conference_code = reg.get('conference_code', '')
                conference_name = reg.get('conference_name', '')

                # Look up conference details if conference_id exists
                if conference_id and conference_id in conferences:
                    conference_data = conferences[conference_id]
                    reg['conference_info'] = {
                        'id': conference_id,
                        'name': conference_data.get('basic_info', {}).get('name', 'Unknown'),
                        'year': conference_data.get('basic_info', {}).get('year', ''),
                        'code': conference_code or conference_data.get('conference_code', ''),
                        'status': conference_data.get('basic_info', {}).get('status', 'unknown')
                    }
                else:
                    # For legacy registrations or missing conference data
                    reg['conference_info'] = {
                        'id': conference_id,
                        'name': conference_name or 'Legacy Conference',
                        'year': '',
                        'code': conference_code or '',
                        'status': 'legacy'
                    }

                registrations.append(reg)

            # Sort by submission date (newest first)
            registrations.sort(key=lambda x: x.get('submission_date', ''), reverse=True)

        return jsonify(registrations)

    except Exception as e:
        print(f"Error exporting registrations: {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/admin/registrations/<registration_id>')
@login_required
@admin_required
def get_registration_details(registration_id):
    try:
        registration_ref = db.reference(f'registrations/{registration_id}')
        registration = registration_ref.get()

        if registration:
            # Update file paths to use the new /uploads route
            if registration.get('payment_proof'):
                # Handle both string (legacy) and dict (new format)
                if isinstance(registration['payment_proof'], str):
                    registration['payment_proof'] = registration['payment_proof'].replace('/static/uploads/', '')
                elif isinstance(registration['payment_proof'], dict):
                    # New format already has the correct structure, keep as is
                    pass
            if registration.get('paper') and registration['paper'].get('file_path'):
                registration['paper']['file_path'] = registration['paper']['file_path'].replace('/static/uploads/', '')

            # Add conference association information
            conference_id = registration.get('conference_id', '')
            conference_code = registration.get('conference_code', '')
            conference_name = registration.get('conference_name', '')

            # Look up conference details if conference_id exists
            conferences = get_all_conferences()
            if conference_id and conference_id in conferences:
                conference_data = conferences[conference_id]
                registration['conference_info'] = {
                    'id': conference_id,
                    'name': conference_data.get('basic_info', {}).get('name', 'Unknown'),
                    'year': conference_data.get('basic_info', {}).get('year', ''),
                    'code': conference_code or conference_data.get('conference_code', ''),
                    'status': conference_data.get('basic_info', {}).get('status', 'unknown')
                }
            else:
                # For legacy registrations or missing conference data
                registration['conference_info'] = {
                    'id': conference_id,
                    'name': conference_name or 'Legacy Conference',
                    'year': '',
                    'code': conference_code or '',
                    'status': 'legacy'
                }

            return jsonify(registration)
        else:
            return jsonify({'error': 'Registration not found'}), 404
    except Exception as e:
        return jsonify({'error': str(e)}), 500

def get_email_template(template_name):
    """Get email template from Firebase or return default template"""
    try:
        templates_ref = db.reference('email_templates').child(template_name)
        template = templates_ref.get()
        if template:
            return template
    except Exception as e:
        print(f"Error fetching template: {e}")
    
    # Default templates if not found in Firebase
    default_templates = {
        'registration_approval': {
            'subject': 'Your Conference Registration Has Been Approved',
            'content': '''Dear {{full_name}},

We are pleased to inform you that your registration for the conference has been approved!

Registration Details:
- Type: {{registration_type}}
- Amount Paid: R {{amount_paid}}

The conference will be held on {{conference_dates}}. We will send you additional information about the schedule and venue details closer to the date.

Thank you for registering for our conference. We look forward to your participation!

Thanks & regards,
Global Conferences'''
        },
        'registration_rejection': {
            'subject': 'Conference Registration Status Update',
            'content': '''Dear {{full_name}},

We regret to inform you that your conference application could not be approved at this time.

Reason: {{rejection_reason}}

If you believe this is an error or would like to discuss this further, please contact our support team at {{support_email}}.

Best regards,
Global Conferences'''
        },
        'registration_reassignment': {
            'subject': 'Your registration has been moved to {{new_conference_name}}',
            'content': '''Dear {{full_name}},

Your conference registration has been reassigned by our administration team (for example, if it was initially linked to the wrong conference).

Previous conference: {{old_conference_name}}
You are now registered for: {{new_conference_name}}
Conference code: {{conference_code}}

Your registration is pending review for this conference. You will be notified separately when it is approved or rejected, according to our usual process.

Open your registration for this conference:
{{registration_portal_url}}

If you have questions, contact us at {{support_email}}.

Thanks & regards,
Global Conferences'''
        }
    }
    
    return default_templates.get(template_name)

def send_registration_email(registration, template_name, **kwargs):
    """Send email notification for registration status update using Resend"""
    try:
        template = get_email_template(template_name)
        if not template:
            raise ValueError(f"Email template '{template_name}' not found")
        
        # Prepare template variables
        template_vars = {
            'full_name': registration.get('full_name', ''),
            'registration_type': registration.get('registration_type', '').replace('_', ' ').title(),
            'amount_paid': registration.get('total_amount', '0'),
            'conference_dates': 'September 15-17, 2024',  # You should get this from your conference settings
            'support_email': 'admin@globalconferences.co.za',
            **kwargs
        }
        
        # Replace template variables
        content = template['content']
        for key, value in template_vars.items():
            content = content.replace('{{' + key + '}}', str(value))
        
        # Send email using Resend
        return send_email(registration.get('email'), template['subject'], content)
    except Exception as e:
        print(f"Error sending email: {e}")
        return False

def send_registration_reassignment_email(registration, old_conference_name, new_conference, new_conference_id):
    """Notify the participant that their registration was moved to another conference (Resend)."""
    try:
        template = get_email_template('registration_reassignment')
        if not template:
            raise ValueError("Email template 'registration_reassignment' not found")

        to_email = (registration.get('email') or '').strip()
        if not to_email:
            print("[EMAIL] registration reassignment: no email on registration record")
            return False

        registration_portal_url = url_for(
            'conference_registration',
            conference_id=new_conference_id,
            _external=True
        )

        template_vars = {
            'full_name': registration.get('full_name', '') or to_email.split('@')[0],
            'email': to_email,
            'old_conference_name': old_conference_name or 'your previous conference',
            'new_conference_name': (new_conference.get('basic_info') or {}).get('name', 'Conference'),
            'conference_code': new_conference.get('conference_code', '') or '',
            'support_email': 'admin@globalconferences.co.za',
            'registration_portal_url': registration_portal_url,
        }

        content = template['content']
        subject = template.get('subject', 'Your registration has been updated')
        for key, value in template_vars.items():
            token = '{{' + key + '}}'
            content = content.replace(token, str(value))
            subject = subject.replace(token, str(value))

        return send_email(to_email, subject, content)
    except Exception as e:
        print(f"Error sending registration reassignment email: {e}")
        return False

@app.route('/admin/registrations/<registration_id>/status', methods=['POST'])
@login_required
@admin_required
def update_registration_status(registration_id):
    try:
        data = request.get_json()
        status = data.get('status')
        rejection_reason = data.get('rejection_reason')
        send_email = data.get('send_email', False)
        
        if not status:
            return jsonify({'success': False, 'error': 'Status is required'}), 400
        
        # Get registration data
        registration_ref = db.reference(f'registrations/{registration_id}')
        registration_data = registration_ref.get()
        
        if not registration_data:
            return jsonify({'success': False, 'error': 'Registration not found'}), 404
        
        # Update status
        update_data = {
            'payment_status': status,
            'updated_at': datetime.now().isoformat(),
            'updated_by': current_user.email
        }
        
        if status == 'rejected' and rejection_reason:
            update_data['rejection_reason'] = rejection_reason
        
        registration_ref.update(update_data)
        
        # Sync update to nested conference registrations index
        conference_id = registration_data.get('conference_id')
        if conference_id:
            try:
                db.reference(f'conferences/{conference_id}/registrations/{registration_id}').update(update_data)
            except Exception as sync_err:
                print(f"Warning: could not sync status to conference registrations: {sync_err}")
        
        email_sent = False
        if send_email:
            # Send email notification with correct template name
            template_name = 'registration_approval' if status in ['approved', 'paid', 'waived'] else 'registration_rejection'
            email_sent = send_registration_email(
                registration_data,
                template_name,
                rejection_reason=rejection_reason
            )
        
        return jsonify({
            'success': True,
            'email_sent': email_sent
        })
        
    except Exception as e:
        print(f"Error updating registration status: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/registrations/<registration_id>/reassign-conference', methods=['POST'])
@login_required
@admin_required
def reassign_registration_conference(registration_id):
    """Move a registration to another conference; reset admin review to pending and resync pricing."""
    try:
        payload = request.get_json(silent=True) or {}
        new_conference_id = (payload.get('conference_id') or '').strip()

        if not new_conference_id:
            return jsonify({'success': False, 'error': 'conference_id is required'}), 400

        registration_ref = db.reference(f'registrations/{registration_id}')
        registration = registration_ref.get()

        if not registration:
            return jsonify({'success': False, 'error': 'Registration not found'}), 404

        old_conference_id = registration.get('conference_id')
        if not old_conference_id:
            return jsonify({
                'success': False,
                'error': 'This registration is not linked to a conference. Use Assign to conference instead.'
            }), 400

        new_conference = get_conference_data(new_conference_id)
        if not new_conference:
            return jsonify({'success': False, 'error': 'Target conference not found'}), 404

        user_id = registration.get('user_id')
        if not user_id:
            return jsonify({'success': False, 'error': 'Registration has no user_id'}), 400

        if new_conference_id == old_conference_id:
            return jsonify({
                'success': True,
                'noop': True,
                'message': 'Registration is already assigned to this conference.',
                'conference_id': new_conference_id,
                'conference_name': (new_conference.get('basic_info') or {}).get('name', ''),
                'email_sent': False,
            }), 200

        moved_paper_ids = move_paper_submissions_for_registration_reassign(
            old_conference_id,
            new_conference_id,
            registration_id,
            user_id,
            registration,
            new_conference,
            current_user.email,
        )

        now_iso = datetime.now().isoformat()
        workflow_updates = compute_registration_workflow_for_conference(
            user_id, new_conference_id, registration
        )

        base_updates = {
            'conference_id': new_conference_id,
            'conference_name': new_conference['basic_info']['name'],
            'conference_code': new_conference.get('conference_code', ''),
            'payment_status': 'pending',
            'rejection_reason': None,
            'reassigned_at': now_iso,
            'reassigned_by': current_user.email,
            'previous_conference_id': old_conference_id,
            'assigned_at': now_iso,
            'assigned_by': current_user.email,
            'updated_at': now_iso,
            'updated_by': current_user.email,
            **workflow_updates,
        }

        registration_ref.update(base_updates)

        merged = registration_ref.get() or {}
        fees = get_registration_fees() or {}
        merged = sync_conference_registration_pricing(
            registration_id=registration_id,
            registration_data=merged,
            user_id=user_id,
            conference_id=new_conference_id,
            fees=fees
        ) or merged

        final_reg = registration_ref.get() or merged

        old_conf_reg = db.reference(f'conferences/{old_conference_id}/registrations/{registration_id}')
        if old_conf_reg.get():
            old_conf_reg.delete()

        db.reference(f'conferences/{new_conference_id}/registrations/{registration_id}').set(final_reg)

        try:
            user_reg_ref = db.reference(f'user_registrations/{user_id}')
            user_reg_entries = user_reg_ref.get() or {}
            for entry_key, entry in user_reg_entries.items():
                if entry and entry.get('registration_id') == registration_id:
                    user_reg_ref.child(entry_key).update({
                        'conference_id': new_conference_id,
                        'conference_name': new_conference['basic_info']['name'],
                        'status': 'pending',
                    })
        except Exception as sync_err:
            print(f"Warning: could not sync user_registrations index: {sync_err}")

        old_conference_name = registration.get('conference_name') or ''
        if not old_conference_name.strip() and old_conference_id:
            old_conf = get_conference_data(old_conference_id)
            if old_conf:
                old_conference_name = (old_conf.get('basic_info') or {}).get('name', '') or old_conference_id

        email_sent = send_registration_reassignment_email(
            {**registration, **final_reg},
            old_conference_name or old_conference_id,
            new_conference,
            new_conference_id
        )

        return jsonify({
            'success': True,
            'conference_id': new_conference_id,
            'conference_name': new_conference['basic_info']['name'],
            'payment_status': final_reg.get('payment_status'),
            'email_sent': email_sent,
            'papers_moved': moved_paper_ids,
        })

    except Exception as e:
        print(f"Error reassigning registration conference: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/registrations/<registration_id>/payment-proof')
@login_required
@admin_required
def get_payment_proof(registration_id):
    try:
        registration_ref = db.reference(f'registrations/{registration_id}')
        registration = registration_ref.get()
        
        if not registration:
            return jsonify({'error': 'Registration not found'}), 404
            
        if not registration.get('payment_proof'):
            return jsonify({'error': 'No payment proof uploaded'}), 404
            
        # Clean up the file path
        payment_proof = registration['payment_proof']
        if not payment_proof.startswith('payments/'):
            payment_proof = f'payments/{payment_proof}'
            
        return jsonify({'url': payment_proof})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/admin/registrations/<registration_id>/notes', methods=['POST'])
@login_required
@admin_required
def save_registration_notes(registration_id):
    try:
        data = request.get_json()
        notes = data.get('notes', '').strip()
        
        registration_ref = db.reference(f'registrations/{registration_id}')
        registration_ref.update({
            'admin_notes': notes,
            'notes_updated_at': datetime.now().isoformat(),
            'notes_updated_by': current_user.id
        })
        
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500



def send_approval_email(email, registration):
    conference_name = registration.get('conference_name', 'Global Conferences')
    conference_code = registration.get('conference_code', '')
    registration_type = registration.get('registration_type', '').replace('_', ' ').title()
    registration_period = registration.get('registration_period', '').replace('_', ' ').title()
    total_amount = registration.get('total_amount', '')

    subject = f"{conference_name} - Registration Approved"

    body = f"""Dear {registration.get('full_name')},

Your registration for {conference_name} has been approved.
{"Conference Code: " + conference_code if conference_code else ""}

Registration Details:
- Type: {registration_type}
- Period: {registration_period}
- Total Amount: R {total_amount}

{'Your paper submission has been confirmed.' if 'author' in registration_type.lower() else ''}
{'Virtual access details will be sent closer to the conference date.' if 'virtual' in registration_type.lower() else ''}

Thank you for registering for {conference_name}.

Thanks & regards,
Global Conferences"""

    send_email(email, subject, body)

def send_rejection_email(email, registration):
    conference_name = registration.get('conference_name', 'Global Conferences')
    conference_code = registration.get('conference_code', '')

    subject = f"{conference_name} - Registration Update"

    rejection_reason = registration.get('rejection_reason', 'Not specified')
    body = f"""Dear {registration.get('full_name')},

We regret to inform you that your conference application could not be approved at this time.
{"Conference Code: " + conference_code if conference_code else ""}

Reason: {rejection_reason}

If you believe this is an error or would like to discuss this further, please contact our support team at admin@globalconferences.co.za.

Best regards,
Global Conferences"""

    send_email(email, subject, body)


@login_required
@admin_required
def update_submission_comments(submission_id):
    data = request.get_json()
    comments = data.get('comments')
    
    if comments is None:
        return jsonify({'success': False, 'error': 'Comments are required'}), 400
        
    try:
        # Update submission comments in Firebase
        submission_ref = db.reference(f'papers/{submission_id}')
        submission_ref.update({
            'review_comments': comments,
            'updated_at': datetime.utcnow().isoformat(),
            'reviewed_by': current_user.email
        })
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

def send_submission_status_email(email, paper_title, status, comments):
    subject = 'Update on your Global Conferences Paper Submission'
    
    status_messages = {
        'accepted': 'We are pleased to inform you that your paper has been accepted.',
        'rejected': 'We regret to inform you that your paper was not accepted.',
        'revision': 'Your paper requires revisions before it can be accepted.'
    }
    
    body = f"""Dear Author,

This email is regarding your paper submission: "{paper_title}"

{status_messages.get(status, 'Your paper status has been updated.')}

Reviewer Comments:
{comments or 'No additional comments provided.'}

{'Please submit your revised paper through the conference system.' if status == 'revision' else ''}

Thanks & regards,
Global Conferences
"""
    
    send_email(email, subject, body)

@app.route('/admin/announcements', methods=['GET'])
@login_required
@admin_required
def admin_announcements():
    try:
        # Get all announcements from Firebase
        announcements_ref = db.reference('announcements')
        announcements = announcements_ref.get() or {}
        
        # Sort announcements by pinned status and date
        sorted_announcements = dict(sorted(
            announcements.items(),
            key=lambda x: (
                not x[1].get('is_pinned', False),  # Pinned first
                x[1].get('scheduled_date', ''),    # Then by date
                x[1].get('scheduled_time', '')     # Then by time
            ),
            reverse=True
        ))
        
        # Calculate stats for the dashboard
        pinned_count = sum(1 for a in announcements.values() if a.get('is_pinned', False))
        important_count = sum(1 for a in announcements.values() if a.get('type') == 'important')
        
        # Get total users count for subscriber display
        users_ref = db.reference('users')
        users = users_ref.get() or {}
        total_users = len(users)
        
        # Check if Resend is configured
        resend_configured = bool(app.config.get('RESEND_API_KEY'))
        
        # Get sender email
        sender_email = app.config.get('MAIL_DEFAULT_SENDER', 'Global Conferences <noreply@globalconferences.co.za>')
        
        return render_template(
            'admin/announcements.html',
            announcements=sorted_announcements,
            site_design=get_site_design(),
            tinymce_api_key=app.config.get('TINYMCE_API_KEY'),
            pinned_count=pinned_count,
            important_count=important_count,
            total_users=total_users,
            resend_configured=resend_configured,
            sender_email=sender_email
        )
    except Exception as e:
        flash(f'Error loading announcements: {str(e)}', 'error')
        return render_template(
            'admin/announcements.html',
            announcements={},
            site_design=get_site_design(),
            tinymce_api_key=app.config.get('TINYMCE_API_KEY'),
            pinned_count=0,
            important_count=0,
            total_users=0,
            resend_configured=bool(app.config.get('RESEND_API_KEY')),
            sender_email=app.config.get('MAIL_DEFAULT_SENDER', 'Global Conferences <noreply@globalconferences.co.za>')
        )

def send_email(recipients, subject, body, attachments=None, html=None):
    """Send email using Resend API"""
    try:
        recipients_list = recipients if isinstance(recipients, list) else [recipients]
        print(f"[EMAIL] Starting send_email to {len(recipients_list)} recipient(s)")
        print(f"[EMAIL] Subject: {subject}")
        
        # Get Resend API key
        api_key = app.config.get('RESEND_API_KEY')
        if not api_key:
            print("[EMAIL] WARNING: RESEND_API_KEY not configured")
            print("[EMAIL] Email sending skipped - configure RESEND_API_KEY in .env to enable")
            return False
        
        resend.api_key = api_key
        
        # Get sender email from config or Firebase
        sender = app.config.get('MAIL_DEFAULT_SENDER', 'Global Conferences <noreply@globalconferences.co.za>')
        
        # Try to get custom sender from Firebase settings
        try:
            settings_ref = db.reference('email_settings')
            settings = settings_ref.get()
            if settings and settings.get('sender_email'):
                sender = settings.get('sender_email')
        except Exception:
            pass  # Use default sender if Firebase read fails
        
        print(f"[EMAIL] Sending via Resend from: {sender}")
        
        # Build email params
        params = {
            "from": sender,
            "to": recipients_list,
            "subject": subject,
            "text": body,
        }
        
        if html:
            params["html"] = html
        
        # Add attachments if any (Resend supports attachments)
        if attachments:
            print(f"[EMAIL] Adding {len(attachments)} attachments")
            resend_attachments = []
            for attachment in attachments:
                resend_attachments.append({
                    "filename": os.path.basename(attachment.get('path', 'attachment')),
                    "content": base64.b64encode(attachment['data']).decode('utf-8') if isinstance(attachment['data'], bytes) else attachment['data']
                })
            params["attachments"] = resend_attachments
        
        # Send email via Resend
        response = resend.Emails.send(params)
        
        print(f"[EMAIL] ✓ Email sent successfully to {len(recipients_list)} recipient(s)")
        print(f"[EMAIL] Response: {response}")
        return True
        
    except Exception as e:
        print(f"[EMAIL] ✗ Error sending email: {str(e)}")
        import traceback
        traceback.print_exc()
        # Don't re-raise, just log and return False - email failures shouldn't break announcements
        return False

@app.route('/admin/announcements', methods=['POST'])
@login_required
@admin_required
def create_announcement():
    try:
        print("=" * 60)
        print("Creating new announcement...")
        print("=" * 60)
        
        # Create announcements upload directory if it doesn't exist
        upload_path = os.path.join(app.static_folder, 'uploads', 'announcements')
        os.makedirs(upload_path, exist_ok=True)
        
        # Get form data
        title = request.form.get('title')
        content = request.form.get('content')
        announcement_type = request.form.get('type')
        is_pinned = request.form.get('is_pinned') == 'on'
        should_send_email = request.form.get('send_email') == 'on'
        scheduled_date = request.form.get('announcement_date')
        scheduled_time = request.form.get('announcement_time')
        timezone = request.form.get('timezone')
        
        print("Received form data:", {
            'title': title,
            'content': content[:100] + '...' if content else None,
            'type': announcement_type,
            'is_pinned': is_pinned,
            'send_email': should_send_email,
            'date': scheduled_date,
            'time': scheduled_time,
            'timezone': timezone
        })
        
        if not all([title, content, announcement_type, scheduled_date, scheduled_time, timezone]):
            missing_fields = [field for field, value in {
                'title': title,
                'content': content,
                'type': announcement_type,
                'date': scheduled_date,
                'time': scheduled_time,
                'timezone': timezone
            }.items() if not value]
            error_msg = f"Missing required fields: {', '.join(missing_fields)}"
            print("Error:", error_msg)
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'success': False, 'error': error_msg}), 400
            flash(error_msg, 'error')
            return redirect(url_for('admin_announcements'))
        
        # Handle image upload - Upload to Firebase Storage for public URLs (works in emails)
        image_url = None
        if 'image' in request.files:
            file = request.files['image']
            if file and file.filename and allowed_image_file(file.filename):
                try:
                    filename = secure_filename(file.filename)
                    unique_filename = f"announcements/{datetime.now().strftime('%Y%m%d_%H%M%S')}_{filename}"
                    
                    # Upload to Firebase Storage
                    bucket = storage.bucket('giir-66ae6.firebasestorage.app')
                    blob = bucket.blob(unique_filename)
                    
                    # Set content type
                    content_type = file.content_type or 'image/jpeg'
                    blob.content_type = content_type
                    
                    # Upload the file
                    blob.upload_from_file(file, content_type=content_type)
                    
                    # Make the blob publicly accessible
                    blob.make_public()
                    
                    # Get the public URL
                    image_url = blob.public_url
                    print(f"Image uploaded to Firebase Storage: {image_url}")
                    
                except Exception as img_error:
                    print(f"Warning: Failed to upload image to Firebase Storage: {str(img_error)}")
                    import traceback
                    traceback.print_exc()
                    # Continue without image, don't fail the whole announcement
        
        # Format the datetime with timezone
        print(f"Formatting datetime: date={scheduled_date}, time={scheduled_time}, tz={timezone}")
        formatted_datetime = format_datetime_with_timezone(
            scheduled_date,
            scheduled_time,
            timezone
        )
        print(f"Formatted datetime result: {formatted_datetime}")
        
        if not formatted_datetime:
            print("WARNING: formatted_datetime is None or empty, using fallback")
            # Use fallback: just combine date and time without timezone conversion
            formatted_datetime = f"{scheduled_date}T{scheduled_time}:00"
        
        # Create announcement data
        announcement = {
            'title': title,
            'content': content,
            'type': announcement_type,
            'is_pinned': is_pinned,
            'image_url': image_url,
            'scheduled_date': scheduled_date,
            'scheduled_time': scheduled_time,
            'timezone': timezone,
            'formatted_datetime': formatted_datetime,
            'created_at': datetime.now().isoformat(),
            'created_by': current_user.email,
            'updated_at': datetime.now().isoformat()
        }
        
        print("Announcement data prepared:", {k: v for k, v in announcement.items() if k != 'content'})
        print("Saving announcement to Firebase...")
        
        # Save to Firebase
        try:
            announcements_ref = db.reference('announcements')
            new_announcement = announcements_ref.push(announcement)
            announcement_id = new_announcement.key
            print(f"✓ Announcement saved successfully with ID: {announcement_id}")
        except Exception as firebase_error:
            print(f"✗ Firebase error: {str(firebase_error)}")
            import traceback
            traceback.print_exc()
            error_msg = f"Firebase save error: {str(firebase_error)}"
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'success': False, 'error': error_msg}), 500
            flash(error_msg, 'error')
            return redirect(url_for('admin_announcements'))
        
        # Send email notification if requested using Resend
        email_status = None
        if should_send_email:  # Using renamed variable
            try:
                print("[EMAIL] Sending announcement email notifications via Resend...")
                
                # Prepare announcement data for the email service
                announcement_email_data = {
                    'title': title,
                    'content': content,
                    'type': announcement_type,
                    'scheduled_date': scheduled_date,
                    'scheduled_time': scheduled_time,
                    'timezone': timezone,
                    'image_url': image_url
                }
                
                # Use the email service to send batch emails
                users_ref = db.reference('users')
                result = email_service.send_announcement_to_users(users_ref, announcement_email_data)
                
                if result.get('success'):
                    sent_count = result.get('sent_count', 0)
                    email_status = f"Email sent successfully to {sent_count} subscribers."
                    print(f"[EMAIL] ✓ {email_status}")
                    
                    # Update announcement with email status
                    announcements_ref.child(announcement_id).update({
                        'email_sent': True,
                        'email_sent_at': datetime.now().isoformat(),
                        'email_recipients_count': sent_count
                    })
                else:
                    error_msg = result.get('error', 'Unknown error')
                    email_status = f"Email sending failed: {error_msg}"
                    print(f"[EMAIL] ⚠ {email_status}")
            except Exception as e:
                error_msg = f"Error sending email notification: {str(e)}"
                print(f"✗ {error_msg}")
                import traceback
                traceback.print_exc()
                email_status = f"Warning: {error_msg}"  # Don't fail, just warn
        
        # Check if request is AJAX
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        
        print("=" * 60)
        print(f"Announcement creation COMPLETE - AJAX: {is_ajax}")
        print("=" * 60)
        
        if is_ajax:
            return jsonify({
                'success': True, 
                'id': announcement_id,
                'emailStatus': email_status,
                'redirect': url_for('admin_announcements')
            })
        else:
            flash('Announcement created successfully!', 'success')
            if email_status:
                flash(email_status, 'info')
            return redirect(url_for('admin_announcements'))
            
    except Exception as e:
        error_msg = f"Error creating announcement: {str(e)}"
        print(f"✗ {error_msg}")
        import traceback
        traceback.print_exc()
        print("=" * 60)
        
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'error': error_msg}), 500
        else:
            flash(error_msg, 'error')
            return redirect(url_for('admin_announcements'))

@app.route('/admin/announcements/<announcement_id>', methods=['GET'])
@login_required
@admin_required
def get_announcement(announcement_id):
    try:
        announcement_ref = db.reference(f'announcements/{announcement_id}')
        announcement = announcement_ref.get()
        
        if not announcement:
            return jsonify({'success': False, 'error': 'Announcement not found'}), 404
            
        return jsonify({
            'success': True,
            'announcement': announcement
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/announcements/<announcement_id>', methods=['PUT'])
@login_required
@admin_required
def update_announcement(announcement_id):
    try:
        # ===== CHECKPOINT 1: Form Data Validation =====
        print("=" * 60)
        print(f"[EDIT] Starting announcement update for ID: {announcement_id}")
        print("=" * 60)
        
        # Validate required fields
        title = request.form.get('title', '').strip()
        content = request.form.get('content', '').strip()
        announcement_type = request.form.get('type', 'general')
        is_pinned = request.form.get('is_pinned') == 'on'
        send_email = request.form.get('send_email') == 'on'
        scheduled_date = request.form.get('announcement_date', '').strip()
        scheduled_time = request.form.get('announcement_time', '').strip()
        timezone = request.form.get('timezone', 'UTC').strip()
        
        # Validate required fields
        if not title:
            error_msg = "Announcement title is required"
            print(f"✗ {error_msg}")
            return jsonify({'success': False, 'error': error_msg}), 400
        
        if not content:
            error_msg = "Announcement content is required"
            print(f"✗ {error_msg}")
            return jsonify({'success': False, 'error': error_msg}), 400
        
        print(f"✓ Form data validated - Title: {title[:50]}...")
        
        # ===== CHECKPOINT 2: Get Existing Announcement =====
        print("[EDIT] Fetching existing announcement from Firebase...")
        announcement_ref = db.reference(f'announcements/{announcement_id}')
        current_announcement = announcement_ref.get()
        
        if not current_announcement:
            error_msg = f"Announcement not found: {announcement_id}"
            print(f"✗ {error_msg}")
            return jsonify({'success': False, 'error': error_msg}), 404
        
        print(f"✓ Existing announcement retrieved")
        
        # ===== CHECKPOINT 3: Image Handling (Non-Critical) =====
        print("[EDIT] Processing image upload...")
        image_url = current_announcement.get('image_url')
        try:
            if 'image' in request.files:
                file = request.files['image']
                if file and file.filename and allowed_image_file(file.filename):
                    try:
                        # Delete old image if exists
                        if image_url:
                            old_image_path = os.path.join(app.static_folder, image_url.lstrip('/static/'))
                            if os.path.exists(old_image_path):
                                os.remove(old_image_path)
                                print(f"✓ Old image deleted: {image_url}")
                        
                        # Save new image
                        filename = secure_filename(file.filename)
                        unique_filename = f"announcement_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{filename}"
                        upload_path = os.path.join(app.static_folder, 'uploads', 'announcements')
                        os.makedirs(upload_path, exist_ok=True)
                        file_path = os.path.join(upload_path, unique_filename)
                        
                        # Compress and save image
                        img = Image.open(file)
                        img.thumbnail((1200, 800), Image.Resampling.LANCZOS)
                        img.save(file_path, quality=85, optimize=True)
                        
                        image_url = f"/static/uploads/announcements/{unique_filename}"
                        print(f"✓ New image uploaded: {image_url}")
                    except Exception as e:
                        img_error = f"Warning: Image upload failed: {str(e)}"
                        print(f"⚠ {img_error}")
                        # Continue without image - non-critical failure
                        image_url = current_announcement.get('image_url')
        except Exception as e:
            print(f"⚠ Image processing error (non-critical): {str(e)}")
            image_url = current_announcement.get('image_url')
        
        # ===== CHECKPOINT 4: DateTime Formatting =====
        print("[EDIT] Formatting datetime with timezone...")
        formatted_datetime = format_datetime_with_timezone(
            scheduled_date,
            scheduled_time,
            timezone
        )
        
        if not formatted_datetime:
            formatted_datetime = current_announcement.get('formatted_datetime', datetime.now().isoformat())
            print(f"⚠ Using previous datetime: {formatted_datetime}")
        else:
            print(f"✓ Formatted datetime: {formatted_datetime}")
        
        # ===== CHECKPOINT 5: Firebase Update =====
        print("[EDIT] Updating Firebase database...")
        update_data = {
            'title': title,
            'content': content,
            'type': announcement_type,
            'is_pinned': is_pinned,
            'image_url': image_url,
            'scheduled_date': scheduled_date,
            'scheduled_time': scheduled_time,
            'timezone': timezone,
            'formatted_datetime': formatted_datetime,
            'updated_at': datetime.now().isoformat(),
            'updated_by': current_user.email
        }
        
        try:
            announcement_ref.update(update_data)
            print(f"✓ Announcement updated in Firebase")
        except Exception as e:
            error_msg = f"Database update failed: {str(e)}"
            print(f"✗ {error_msg}")
            import traceback
            traceback.print_exc()
            return jsonify({'success': False, 'error': error_msg}), 500
        
        # ===== CHECKPOINT 6: Email Notification (Non-Critical) =====
        print("[EDIT] Processing email notification via Resend...")
        email_status = None
        if send_email:
            try:
                # Prepare announcement data for email
                announcement_email_data = {
                    'title': f"Updated: {title}",
                    'content': content,
                    'type': announcement_type,
                    'scheduled_date': scheduled_date,
                    'scheduled_time': scheduled_time,
                    'timezone': timezone,
                    'image_url': image_url
                }
                
                # Use the email service to send batch emails
                users_ref = db.reference('users')
                result = email_service.send_announcement_to_users(users_ref, announcement_email_data)
                
                if result.get('success'):
                    sent_count = result.get('sent_count', 0)
                    email_status = f"✓ Email sent successfully to {sent_count} subscribers"
                    print(f"[EMAIL] {email_status}")
                    
                    # Update announcement with email status
                    announcement_ref.update({
                        'email_sent': True,
                        'email_sent_at': datetime.now().isoformat(),
                        'email_recipients_count': sent_count
                    })
                else:
                    email_status = f"Warning: {result.get('error', 'Unknown error')}"
                    print(f"[EMAIL] ✗ {email_status}")
            except Exception as e:
                error_msg = f"Error sending email notification: {str(e)}"
                print(f"[EMAIL] ✗ {error_msg}")
                import traceback
                traceback.print_exc()
                email_status = f"Warning: {error_msg}"  # Don't fail, just warn
        
        # Check if request is AJAX
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        
        print("=" * 60)
        print(f"Announcement update COMPLETE - AJAX: {is_ajax}")
        print("=" * 60)
        
        return jsonify({
            'success': True,
            'id': announcement_id,
            'emailStatus': email_status,
            'redirect': url_for('admin_announcements')
        })
    
    except Exception as e:
        error_msg = f"Error updating announcement: {str(e)}"
        print(f"✗ {error_msg}")
        import traceback
        traceback.print_exc()
        print("=" * 60)
        
        return jsonify({'success': False, 'error': error_msg}), 500

@app.route('/admin/announcements/<announcement_id>', methods=['DELETE'])
@login_required
@admin_required
def delete_announcement(announcement_id):
    try:
        # ===== CHECKPOINT 1: Fetch Announcement =====
        print("=" * 60)
        print(f"[DELETE] Starting announcement deletion for ID: {announcement_id}")
        print("=" * 60)
        
        announcement_ref = db.reference(f'announcements/{announcement_id}')
        announcement = announcement_ref.get()
        
        if not announcement:
            error_msg = f"Announcement not found: {announcement_id}"
            print(f"✗ {error_msg}")
            return jsonify({'success': False, 'error': error_msg}), 404
        
        print(f"✓ Announcement retrieved - Title: {announcement.get('title', 'Unknown')}")
        
        # ===== CHECKPOINT 2: Delete Associated Image (Non-Critical) =====
        print("[DELETE] Cleaning up associated image file...")
        try:
            if announcement.get('image_url'):
                image_path = os.path.join(app.static_folder, announcement['image_url'].lstrip('/static/'))
                if os.path.exists(image_path):
                    os.remove(image_path)
                    print(f"✓ Image deleted: {announcement['image_url']}")
                else:
                    print(f"⚠ Image file not found on disk: {announcement['image_url']}")
            else:
                print(f"ℹ No image associated with announcement")
        except Exception as e:
            print(f"⚠ Image cleanup failed (non-critical): {str(e)}")
            # Continue with deletion even if image cleanup fails
        
        # ===== CHECKPOINT 3: Delete from Firebase =====
        print("[DELETE] Removing announcement from Firebase...")
        try:
            announcement_ref.delete()
            print(f"✓ Announcement deleted from Firebase")
        except Exception as e:
            error_msg = f"Database deletion failed: {str(e)}"
            print(f"✗ {error_msg}")
            import traceback
            traceback.print_exc()
            return jsonify({'success': False, 'error': error_msg}), 500
        
        # ===== SUCCESS: Return success response =====
        print("=" * 60)
        print(f"[DELETE] Announcement deletion COMPLETE - ID: {announcement_id}")
        print("=" * 60)
        
        return jsonify({'success': True, 'message': 'Announcement deleted successfully'})
    
    except Exception as e:
        error_msg = f"Error deleting announcement: {str(e)}"
        print(f"✗ {error_msg}")
        import traceback
        traceback.print_exc()
        print("=" * 60)
        
        return jsonify({'success': False, 'error': error_msg}), 500

@app.route('/admin/schedule')
@login_required
@admin_required
def admin_schedule():
    try:
        # Get all schedule sessions from Firebase
        schedule_ref = db.reference('schedule')
        schedule = schedule_ref.get()
        
        # Group sessions by day
        grouped_schedule = {}
        if schedule:
            for session_id, session in schedule.items():
                day = session['day']
                if day not in grouped_schedule:
                    grouped_schedule[day] = {}
                grouped_schedule[day][session_id] = session
            
            # Sort sessions within each day by start time
            for day in grouped_schedule:
                grouped_schedule[day] = dict(sorted(
                    grouped_schedule[day].items(),
                    key=lambda x: x[1]['start_time']
                ))

        # Get schedule programme from Firebase
        programme_ref = db.reference('schedule_programme')
        programme = programme_ref.get() or {}
        if not programme:
            programme = {
                'title': 'Conference Programme',
                'file_url': '',
                'file_size': '',
                'updated_at': '',
                'visible': True
            }

        return render_template('admin/schedule.html', site_design=get_site_design(),
                             schedule=grouped_schedule,
                             schedule_days=SCHEDULE_DAYS,
                             tracks=TRACKS,
                             programme=programme)
    except Exception as e:
        flash(f'Error loading schedule: {str(e)}', 'error')
        return render_template('admin/schedule.html', site_design=get_site_design(),
                             schedule={},
                             schedule_days=SCHEDULE_DAYS,
                             tracks=TRACKS,
                             programme={'title': 'Conference Programme', 'file_url': '', 'file_size': '', 'updated_at': '', 'visible': False})

@app.route('/admin/schedule/programme', methods=['POST'])
@login_required
@admin_required
def admin_schedule_programme():
    try:
        programme_data = {
            'title': request.form.get('programme[title]', 'Conference Programme'),
            'file_url': request.form.get('programme[existing_file]', ''),
            'file_size': request.form.get('programme[existing_size]', ''),
            'updated_at': request.form.get('programme[existing_updated_at]', ''),
            'visible': 'programme[visible]' in request.form
        }

        # Check if program was deleted
        if request.form.get('delete_programme') == 'true':
            programme_data['file_url'] = ''
            programme_data['file_size'] = ''
            programme_data['updated_at'] = ''

        # Check for new programme file upload
        if 'programme_file' in request.files:
            file = request.files['programme_file']
            if file and file.filename:
                if file.filename.lower().endswith('.pdf'):
                    try:
                        filename = secure_filename(file.filename)
                        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                        firebase_filename = f"programme/{timestamp}_{filename}"
                        
                        bucket = storage.bucket()
                        blob = bucket.blob(firebase_filename)
                        
                        # Read & upload file
                        file.seek(0)
                        file_data = file.read()
                        file_size_bytes = len(file_data)
                        if file_size_bytes < 1024 * 1024:
                            file_size_formatted = f"{file_size_bytes / 1024:.1f} KB"
                        else:
                            file_size_formatted = f"{file_size_bytes / (1024 * 1024):.1f} MB"
                        
                        blob.upload_from_string(file_data, content_type='application/pdf')
                        blob.make_public()
                        
                        programme_data.update({
                            'file_url': blob.public_url,
                            'file_size': file_size_formatted,
                            'updated_at': datetime.now().isoformat(),
                            'firebase_path': firebase_filename
                        })
                    except Exception as storage_err:
                        print(f"Error uploading programme to Storage: {str(storage_err)}")
                        flash(f"Failed to upload programme: {str(storage_err)}", 'error')
                        return redirect(url_for('admin_schedule'))
                else:
                    flash("Only PDF files are allowed for the Conference Programme.", 'error')
                    return redirect(url_for('admin_schedule'))
        
        db.reference('schedule_programme').set(programme_data)
        flash('Conference Programme updated successfully!', 'success')
    except Exception as e:
        print(f"Error updating schedule programme: {str(e)}")
        flash('Error updating Conference Programme', 'error')
        
    return redirect(url_for('admin_schedule'))

@app.route('/admin/schedule', methods=['POST'])
@login_required
@admin_required
def create_session():
    try:
        data = request.get_json()
        
        # Validate required fields
        required_fields = ['day', 'track', 'start_time', 'end_time', 'title', 'type']
        for field in required_fields:
            if not data.get(field):
                return jsonify({'success': False, 'error': f'Missing required field: {field}'}), 400
        
        # Validate time format
        try:
            start_time = datetime.strptime(data['start_time'], '%H:%M').strftime('%H:%M')
            end_time = datetime.strptime(data['end_time'], '%H:%M').strftime('%H:%M')
            if end_time <= start_time:
                return jsonify({'success': False, 'error': 'End time must be after start time'}), 400
        except ValueError:
            return jsonify({'success': False, 'error': 'Invalid time format'}), 400
        
        # Create new session
        session = {
            'day': data['day'],
            'track': data['track'],
            'start_time': start_time,
            'end_time': end_time,
            'title': data['title'],
            'type': data['type'],
            'speakers': data.get('speakers', ''),
            'description': data.get('description', ''),
            'created_at': datetime.now().isoformat(),
            'created_by': current_user.email,
            'updated_at': datetime.now().isoformat()
        }
        
        # Save to Firebase
        schedule_ref = db.reference('schedule')
        new_session = schedule_ref.push(session)
        
        return jsonify({'success': True, 'id': new_session.key})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/schedule/<session_id>', methods=['PUT'])
@login_required
@admin_required
def update_session(session_id):
    try:
        data = request.get_json()
        
        # Validate required fields
        required_fields = ['day', 'track', 'start_time', 'end_time', 'title', 'type']
        for field in required_fields:
            if not data.get(field):
                return jsonify({'success': False, 'error': f'Missing required field: {field}'}), 400
        
        # Validate time format
        try:
            start_time = datetime.strptime(data['start_time'], '%H:%M').strftime('%H:%M')
            end_time = datetime.strptime(data['end_time'], '%H:%M').strftime('%H:%M')
            if end_time <= start_time:
                return jsonify({'success': False, 'error': 'End time must be after start time'}), 400
        except ValueError:
            return jsonify({'success': False, 'error': 'Invalid time format'}), 400
        
        # Update session
        session_ref = db.reference(f'schedule/{session_id}')
        current_session = session_ref.get()
        
        if not current_session:
            return jsonify({'success': False, 'error': 'Session not found'}), 404
        
        update_data = {
            'day': data['day'],
            'track': data['track'],
            'start_time': start_time,
            'end_time': end_time,
            'title': data['title'],
            'type': data['type'],
            'speakers': data.get('speakers', ''),
            'description': data.get('description', ''),
            'updated_at': datetime.now().isoformat(),
            'updated_by': current_user.email
        }
        
        session_ref.update(update_data)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/schedule/<session_id>', methods=['DELETE'])
@login_required
@admin_required
def delete_session(session_id):
    try:
        # Delete session from Firebase
        session_ref = db.reference(f'schedule/{session_id}')
        session = session_ref.get()
        
        if not session:
            return jsonify({'success': False, 'error': 'Session not found'}), 404
        
        session_ref.delete()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/email-templates')
@login_required
@admin_required
def admin_email_templates():
    try:
        # Get all email templates from Firebase
        templates_ref = db.reference('email_templates')
        templates = templates_ref.get()
        
        # Sort templates by category and last updated
        if templates:
            sorted_templates = dict(sorted(
                templates.items(),
                key=lambda x: (x[1].get('category', ''), x[1].get('updated_at', '')),
                reverse=True
            ))
        else:
            sorted_templates = {}

        public_base = get_public_base_url()
        logo_cfg = (app.config.get('EMAIL_LOGO_URL') or '').strip()
        if logo_cfg.startswith('/') and public_base:
            logo_cfg = f"{public_base.rstrip('/')}{logo_cfg}"
        system_emails = get_system_email_catalog(public_base, logo_cfg)
        _preview_pdf_url = url_for('admin_preview_acceptance_letter_pdf')
        for _item in system_emails:
            if _item.get('id') == 'paper_accepted':
                _item['pdf_preview_url'] = _preview_pdf_url
                break

        return render_template(
            'admin/email_templates.html',
            site_design=get_site_design(),
            templates=sorted_templates,
            system_emails=system_emails,
        )
    except Exception as e:
        flash(f'Error loading email templates: {str(e)}', 'error')
        _fallback_catalog = get_system_email_catalog('', '')
        _preview_pdf_url = url_for('admin_preview_acceptance_letter_pdf')
        for _item in _fallback_catalog:
            if _item.get('id') == 'paper_accepted':
                _item['pdf_preview_url'] = _preview_pdf_url
                break
        return render_template(
            'admin/email_templates.html',
            site_design=get_site_design(),
            templates={},
            system_emails=_fallback_catalog,
        )


@app.route('/admin/email-templates/preview/acceptance-letter.pdf')
@login_required
@admin_required
def admin_preview_acceptance_letter_pdf():
    """Sample acceptance letter PDF for admin email-templates preview (same generator as live emails)."""
    try:
        paper_data = {
            'paper_title': 'Innovation Pathways in Global Research',
            'paper_id': 'SUB-2026-0042',
            'presentation_type': 'oral_presentation',
            'updated_at': datetime.now().isoformat(),
            'authors': [
                {'name': 'Dr. Jane Researcher'},
                {'name': 'Prof. A. Coauthor'},
            ],
            'conference_id': 'preview-sample-conf',
        }
        conference_data = {
            'conference_id': 'preview-sample-conf',
            'conference_code': 'GC2026',
            'basic_info': {
                'name': 'Global Conferences 2026',
                'location': 'Cape Town, South Africa',
                'start_date': '2026-09-15',
                'end_date': '2026-09-17',
            },
        }
        registration_data = {
            'conference_code': 'GC2026',
            'total_amount': 3500.0,
        }
        comments = (
            'The committee congratulates you on a strong contribution. '
            'Please upload your camera-ready version by the stated deadline.'
        )
        pdf_bytes = generate_acceptance_letter_pdf(
            paper_data,
            conference_data,
            registration_data=registration_data,
            comments=comments,
        )
        resp = make_response(pdf_bytes)
        resp.headers['Content-Type'] = 'application/pdf'
        resp.headers['Content-Disposition'] = 'inline; filename="sample-acceptance-letter.pdf"'
        resp.headers['Cache-Control'] = 'no-store'
        return resp
    except Exception as e:
        print(f'[admin] acceptance letter PDF preview: {e}')
        return (f'Could not build sample PDF: {e}', 500, {'Content-Type': 'text/plain; charset=utf-8'})


@app.route('/admin/email-templates', methods=['POST'])
@login_required
@admin_required
def create_email_template():
    try:
        data = request.get_json()
        
        # Validate required fields
        required_fields = ['name', 'category', 'subject', 'body']
        for field in required_fields:
            if not data.get(field):
                return jsonify({'success': False, 'error': f'Missing required field: {field}'}), 400
        
        # Create new template
        template = {
            'name': data['name'],
            'category': data['category'],
            'subject': data['subject'],
            'body': data['body'],
            'created_at': datetime.now().isoformat(),
            'created_by': current_user.email,
            'updated_at': datetime.now().isoformat()
        }
        
        # Save to Firebase
        templates_ref = db.reference('email_templates')
        new_template = templates_ref.push(template)
        
        return jsonify({'success': True, 'id': new_template.key})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/email-templates/<template_id>', methods=['PUT'])
@login_required
@admin_required
def update_email_template(template_id):
    try:
        data = request.get_json()
        
        # Validate required fields
        required_fields = ['name', 'category', 'subject', 'body']
        for field in required_fields:
            if not data.get(field):
                return jsonify({'success': False, 'error': f'Missing required field: {field}'}), 400
        
        # Update template
        template_ref = db.reference(f'email_templates/{template_id}')
        current_template = template_ref.get()
        
        if not current_template:
            return jsonify({'success': False, 'error': 'Template not found'}), 404
        
        update_data = {
            'name': data['name'],
            'category': data['category'],
            'subject': data['subject'],
            'body': data['body'],
            'updated_at': datetime.now().isoformat(),
            'updated_by': current_user.email
        }
        
        template_ref.update(update_data)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/email-templates/<template_id>', methods=['DELETE'])
@login_required
@admin_required
def delete_email_template(template_id):
    try:
        # Delete template from Firebase
        template_ref = db.reference(f'email_templates/{template_id}')
        template = template_ref.get()
        
        if not template:
            return jsonify({'success': False, 'error': 'Template not found'}), 404
        
        template_ref.delete()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

# Helper function to render email with template
def render_email_template(template_id, context):
    try:
        template_ref = db.reference(f'email_templates/{template_id}')
        template = template_ref.get()
        
        if not template:
            return None, None
            
        # Replace variables in subject and body
        subject = template['subject']
        body = template['body']
        
        for key, value in context.items():
            placeholder = '{{' + key + '}}'
            subject = subject.replace(placeholder, str(value))
            body = body.replace(placeholder, str(value))
            
        return subject, body
    except Exception as e:
        print(f"Error rendering email template: {str(e)}")
        return None, None

# Add these helper functions at the top level
def validate_associate_data(name, description, logo_url):
    """Validate associate data fields"""
    if not name or not name.strip():
        raise ValueError("Associate name is required")
    if not description or not description.strip():
        raise ValueError("Associate description is required")
    if not logo_url or not logo_url.strip():
        raise ValueError("Associate logo is required")
    return True

def save_associate_logo(logo_file, existing_logo=None):
    """Save associate logo to Firebase Storage and return the public URL"""
    if not logo_file or not logo_file.filename:
        if existing_logo:
            return existing_logo
        raise ValueError("Logo file is required")
    
    if not allowed_image_file(logo_file.filename):
        raise ValueError("Invalid image format. Allowed formats: PNG, JPG, JPEG, GIF")
    
    try:
        # Initialize Firebase Storage bucket
        bucket = storage.bucket()
                            
        # Generate unique filename
        filename = secure_filename(logo_file.filename)
        unique_filename = f"associates/logos/{datetime.now().strftime('%Y%m%d_%H%M%S')}_{filename}"
        
        # Create a new blob and upload the file
        blob = bucket.blob(unique_filename)
        # Set content type
        content_type = logo_file.content_type or 'image/jpeg'
        blob.content_type = content_type
        
        # Compress image if needed
        img_data = compress_image(logo_file, max_size_kb=500)
        
        # Upload the file
        blob.upload_from_string(
            img_data,
            content_type=content_type
        )
        
        # Make the blob publicly accessible
        blob.make_public()
        
        # Return the public URL
        return blob.public_url
        
    except Exception as e:
        print(f"Error saving logo to Firebase Storage: {str(e)}")
        raise ValueError(f"Error saving logo: {str(e)}")

def process_associates_data(request_form, request_files):
    """Process associates data from the form submission"""
    try:
        print("Received files in process_associates_data:", request_files.keys())
        associates = []
        errors = []
        bucket = storage.bucket()

        # Process existing associates
        existing_ids = request_form.getlist('existing_associate_ids[]')
        existing_logos = request_form.getlist('existing_associate_logos[]')
        
        print(f"Processing {len(existing_ids)} existing associates")
        
        # Check total number of associates (existing + new)
        new_files = request_files.getlist('new_associate_logos')
        total_associates = len(existing_ids) + len(new_files)
        MAX_ASSOCIATES = 10  # Maximum number of associates allowed
        
        if total_associates > MAX_ASSOCIATES:
            raise ValueError(f"Maximum number of associates ({MAX_ASSOCIATES}) exceeded. Please remove some logos before adding new ones.")
        
        # Handle existing associates
        for i, associate_id in enumerate(existing_ids):
            try:
                logo_url = existing_logos[i]
                logo_key = f'associate_logo_{associate_id}'
                
                if logo_key in request_files and request_files[logo_key].filename:
                    # Delete old logo if it exists
                    try:
                        if logo_url and logo_url.startswith('https://'):
                            blob_path = logo_url.split('/o/')[1].split('?')[0]
                            blob_path = blob_path.replace('%2F', '/')
                            blob = bucket.blob(blob_path)
                            if blob.exists():
                                blob.delete()
                                print(f"Successfully deleted old logo: {blob_path}")
                    except Exception as e:
                        print(f"Error deleting old logo: {str(e)}")

                    # Save new logo
                    logo_url = save_associate_logo(request_files[logo_key])
                
                associates.append({
                    'id': associate_id,
                    'logo': logo_url,
                    'name': 'Associate',
                    'description': ''
                })
                
            except Exception as e:
                errors.append(f"Error processing associate {associate_id}: {str(e)}")

        # Process new associate logos from multiple file upload
        if 'new_associate_logos' in request_files:
            new_files = request_files.getlist('new_associate_logos')
            print(f"Processing {len(new_files)} new associate logos")
            
            for file in new_files:
                if file and file.filename:
                    try:
                        logo_url = save_associate_logo(file)
                        associates.append({
                            'id': str(uuid.uuid4()),
                            'logo': logo_url,
                            'name': 'New Associate',
                            'description': ''
                        })
                        print(f"Successfully added new associate logo: {logo_url}")
                    except Exception as e:
                        print(f"Error processing new logo: {str(e)}")
                        errors.append(str(e))

        if errors:
            print("Errors during associate processing:", errors)
            raise Exception('\n'.join(errors))

        print(f"Successfully processed {len(associates)} total associates")
        return associates

    except Exception as e:
        print(f"Error in process_associates_data: {str(e)}")
        raise e

@app.route('/admin/home-content', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_home_content():
    try:
        content_ref = db.reference('home_content')
        
        if request.method == 'POST':
            try:
                # Initialize update_data with default structure
                update_data = {
                    'welcome': {
                        'title': request.form.get('welcome[title]', ''),
                        'subtitle': request.form.get('welcome[subtitle]', ''),
                        'conference_date': request.form.get('welcome[conference_date]', ''),
                        'message': request.form.get('welcome[message]', ''),
                        'subtitle_marquee': 'welcome[subtitle_marquee]' in request.form
                    },
                    'hero': {
                        'images': [],
                        'conference': {
                            'theme': request.form.get('conference[theme]', ''),
                            'date': request.form.get('conference[date]', ''),
                            'time': request.form.get('conference[time]', ''),
                            'city': request.form.get('conference[city]', ''),
                            'highlights': request.form.get('conference[highlights]', ''),
                            'show_countdown': 'conference[show_countdown]' in request.form
                        }
                    },
                    'featured_conferences_display_mode': request.form.get('featured_conferences_display_mode', 'manual'),
                    'selected_conference_ids': request.form.getlist('selected_conference_ids[]'),
                    'conference_theme_overrides': {},  # filled after current_content is fetched below
                    'vmo': {
                        'vision': request.form.get('vmo[vision]', ''),
                        'mission': request.form.get('vmo[mission]', ''),
                        'objectives': request.form.get('vmo[objectives]', '')
                    },
                    'associates': [],
                    'footer': {
                        'contact_email': request.form.get('footer[contact_email]', ''),
                        'contact_phone': request.form.get('footer[contact_phone]', ''),
                        'address': request.form.get('footer[address]', ''),
                        'copyright': request.form.get('footer[copyright]', ''),
                        'social_media': {
                            'facebook': request.form.get('footer[social_media][facebook]', ''),
                            'twitter': request.form.get('footer[social_media][twitter]', ''),
                            'linkedin': request.form.get('footer[social_media][linkedin]', '')
                        }
                    }
                }

                # Get current content for existing images and preserved overrides
                current_content = content_ref.get() or {}

                # Merge conference theme overrides: keep existing, apply edited theme if a conference was loaded
                existing_overrides = (
                    current_content.get('conference_theme_overrides')
                    or current_content.get('conference_name_overrides')  # migrate old key
                    or {}
                )
                loaded_conf_id = request.form.get('loaded_conference_id', '').strip()
                edited_theme = request.form.get('conference[theme]', '').strip()
                if loaded_conf_id and edited_theme:
                    # Single conference was explicitly loaded — override just that one
                    existing_overrides[loaded_conf_id] = edited_theme
                    # Also write the theme back to the conference's own DB record
                    try:
                        db.reference(f'conferences/{loaded_conf_id}/basic_info/theme').set(edited_theme)
                    except Exception as theme_err:
                        print(f"Warning: could not write theme back to conference record: {theme_err}")
                elif edited_theme:
                    # No specific conference was loaded via the dropdown but a theme was typed.
                    # Apply the override to every currently selected conference so dynamic
                    # mode reflects the change (handles the multi-select case).
                    selected_ids = request.form.getlist('selected_conference_ids[]')
                    for cid in selected_ids:
                        if cid:
                            existing_overrides[cid] = edited_theme
                            # Also write back to each selected conference's DB record
                            try:
                                db.reference(f'conferences/{cid}/basic_info/theme').set(edited_theme)
                            except Exception as theme_err:
                                print(f"Warning: could not write theme back to conference {cid}: {theme_err}")
                update_data['conference_theme_overrides'] = existing_overrides

                if 'hero' in current_content and 'images' in current_content['hero']:
                    update_data['hero']['images'] = current_content['hero']['images']

                # Process deleted hero images
                deleted_images = request.form.getlist('deleted_hero_images[]')
                if deleted_images:
                    update_data['hero']['images'] = [
                        img for img in update_data['hero']['images'] 
                        if img['url'] not in deleted_images
                    ]

                # Process new hero images
                if 'hero_images' in request.files:
                    for file in request.files.getlist('hero_images'):
                        if file and file.filename:
                            try:
                                validate_image(file, image_type='hero')
                                bucket = storage.bucket()
                                filename = secure_filename(file.filename)
                                unique_filename = f"hero/images/{datetime.now().strftime('%Y%m%d_%H%M%S')}_{filename}"
                                blob = bucket.blob(unique_filename)
                                content_type = file.content_type or 'image/jpeg'
                                blob.content_type = content_type
                                img_data = compress_image(file, max_size_kb=800)
                                blob.upload_from_string(img_data, content_type=content_type)
                                blob.make_public()
                                update_data['hero']['images'].append({
                                    'url': blob.public_url,
                                    'alt': filename
                                })
                            except Exception as e:
                                print(f"Error processing hero image: {str(e)}")
                                continue

                # Process associates
                existing_ids = request.form.getlist('existing_associate_ids[]')
                existing_logos = request.form.getlist('existing_associate_logos[]')
                
                # Handle existing associates
                for i, associate_id in enumerate(existing_ids):
                    if i < len(existing_logos):
                        update_data['associates'].append({
                            'id': associate_id,
                            'logo': existing_logos[i]
                        })

                # Process new associate logos
                if 'new_associate_logos' in request.files:
                    for file in request.files.getlist('new_associate_logos'):
                        if file and file.filename:
                            try:
                                validate_image(file)
                                bucket = storage.bucket()
                                filename = secure_filename(file.filename)
                                unique_filename = f"associates/logos/{datetime.now().strftime('%Y%m%d_%H%M%S')}_{filename}"
                                blob = bucket.blob(unique_filename)
                                content_type = file.content_type or 'image/jpeg'
                                blob.content_type = content_type
                                img_data = compress_image(file, max_size_kb=500)
                                blob.upload_from_string(img_data, content_type=content_type)
                                blob.make_public()
                                update_data['associates'].append({
                                    'id': str(uuid.uuid4()),
                                    'logo': blob.public_url
                                })
                            except Exception as e:
                                print(f"Error processing associate logo: {str(e)}")
                                continue

                # Process downloads
                update_data['downloads'] = process_downloads_data(request)

                # Retain existing programme data in home_content
                if 'programme' in current_content:
                    update_data['programme'] = current_content['programme']

                # Save the updated content
                content_ref.set(update_data)
                
                # Check if request wants JSON response
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return jsonify({'success': True})
                
                flash('Home content updated successfully!', 'success')
                return redirect(url_for('admin_home_content'))

            except Exception as e:
                print(f"Error updating home content: {str(e)}")
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return jsonify({'success': False, 'error': str(e)})
                flash('Error updating home content', 'error')
                return redirect(url_for('admin_home_content'))

        # GET request - render template
        home_content = content_ref.get() or {}
        
        # Ensure all required fields exist with defaults
        if not home_content or 'welcome' not in home_content:
            home_content.setdefault('welcome', {})
        home_content['welcome'].setdefault('title', '')
        home_content['welcome'].setdefault('subtitle', '')
        home_content['welcome'].setdefault('conference_date', '')
        home_content['welcome'].setdefault('message', '')
        home_content['welcome'].setdefault('subtitle_marquee', False)
        
        if 'hero' not in home_content:
            home_content['hero'] = {}
        if 'images' not in home_content['hero']:
            home_content['hero']['images'] = []
        if 'conference' not in home_content['hero']:
            home_content['hero']['conference'] = {}
        home_content['hero']['conference'].setdefault('name', '')
        # Migrate: populate 'theme' from old 'name' field if 'theme' not yet saved
        if not home_content['hero']['conference'].get('theme'):
            home_content['hero']['conference']['theme'] = home_content['hero']['conference'].get('name', '')
        home_content['hero']['conference'].setdefault('theme', '')
        home_content['hero']['conference'].setdefault('date', '')
        home_content['hero']['conference'].setdefault('time', '')
        home_content['hero']['conference'].setdefault('city', '')
        home_content['hero']['conference'].setdefault('highlights', '')
        home_content['hero']['conference'].setdefault('show_countdown', False)
        
        # Auto-populate with 2026 conference if conference fields are empty
        if not home_content['hero']['conference'].get('name'):
            try:
                conferences = get_all_conferences()
                if conferences:
                    # Find the 2026 ICETL conference
                    for conf_id, conf_data in conferences.items():
                        if conf_data and conf_data.get('basic_info'):
                            basic_info = conf_data['basic_info']
                            year = basic_info.get('year')
                            abbreviation = basic_info.get('abbreviation', '').upper()
                            # Look for ICETL-2026 or any 2026 conference
                            if year == 2026 and ('ICETL' in abbreviation or 'ETL' in abbreviation):
                                conf_name = basic_info.get('name', '')
                                description = basic_info.get('description', '')
                                
                                # Populate Welcome Message fields if empty
                                if not home_content['welcome'].get('title'):
                                    # Extract conference name for title (e.g., "International Conference on Social Science, Education and Learning (ICETL-2026)")
                                    home_content['welcome']['title'] = conf_name.split('(')[0].strip() if '(' in conf_name else conf_name
                                
                                if not home_content['welcome'].get('subtitle'):
                                    # Use abbreviation and year for subtitle
                                    home_content['welcome']['subtitle'] = f"{abbreviation}-{year}" if abbreviation else f"Conference {year}"
                                
                                if not home_content['welcome'].get('message'):
                                    # Extract first paragraph from description for welcome message
                                    if description:
                                        # Get first paragraph or first few sentences
                                        paragraphs = description.split('\n\n')
                                        if paragraphs:
                                            first_para = paragraphs[0].strip()
                                            # If too long, take first few sentences
                                            sentences = first_para.split('.')
                                            if len(sentences) > 3:
                                                message = '. '.join(sentences[:2]).strip() + '.'
                                            else:
                                                message = first_para
                                            home_content['welcome']['message'] = message
                                        else:
                                            # Fallback: use first few sentences
                                            sentences = description.split('.')[:2]
                                            message = '. '.join([s.strip() for s in sentences if s.strip()]).strip()
                                            if message:
                                                home_content['welcome']['message'] = message + '.'
                                
                                # Populate conference data
                                home_content['hero']['conference']['name'] = conf_name
                                start_date = basic_info.get('start_date', '')
                                end_date = basic_info.get('end_date', '')
                                if start_date and end_date:
                                    # Format date range for welcome section
                                    try:
                                        start_dt = datetime.strptime(start_date, '%Y-%m-%d')
                                        end_dt = datetime.strptime(end_date, '%Y-%m-%d')
                                        if start_dt.month == end_dt.month:
                                            date_str = start_dt.strftime('%B %d') + ' - ' + end_dt.strftime('%d, %Y')
                                        else:
                                            date_str = start_dt.strftime('%B %d') + ' - ' + end_dt.strftime('%B %d, %Y')
                                        home_content['hero']['conference']['date'] = start_date  # Store ISO format for form
                                        # Only update welcome date if it's empty
                                        if not home_content['welcome'].get('conference_date'):
                                            home_content['welcome']['conference_date'] = date_str  # Store formatted for display
                                    except Exception as e:
                                        print(f"Error formatting date: {e}")
                                        home_content['hero']['conference']['date'] = start_date
                                        if not home_content['welcome'].get('conference_date'):
                                            home_content['welcome']['conference_date'] = f"{start_date} to {end_date}"
                                location = basic_info.get('location', '')
                                if location:
                                    # Extract city from location (e.g., "Toronto, Ontario, Canada" -> "Toronto")
                                    city = location.split(',')[0].strip()
                                    home_content['hero']['conference']['city'] = city
                                # Set default time for virtual conferences
                                home_content['hero']['conference']['time'] = '09:00'
                                # Set highlights from description
                                if description:
                                    # Extract first few sentences as highlights
                                    sentences = description.split('.')[:3]
                                    highlights = '\n'.join([s.strip() + '.' for s in sentences if s.strip()])
                                    home_content['hero']['conference']['highlights'] = highlights
                                break
            except Exception as e:
                print(f"Error loading conferences for auto-population: {e}")
                import traceback
                traceback.print_exc()
        
        # Ensure VMO section exists before checking/restoring
        if 'vmo' not in home_content:
            home_content['vmo'] = {}
        home_content['vmo'].setdefault('vision', '')
        home_content['vmo'].setdefault('mission', '')
        home_content['vmo'].setdefault('objectives', '')
        
        # Restore Vision, Mission & Objectives if they were deleted/empty
        if not home_content['vmo'].get('vision') or not home_content['vmo'].get('mission') or not home_content['vmo'].get('objectives'):
            # Restore from default_content
            if not home_content['vmo'].get('vision'):
                home_content['vmo']['vision'] = default_content['vmo']['vision']
            if not home_content['vmo'].get('mission'):
                home_content['vmo']['mission'] = default_content['vmo']['mission']
            if not home_content['vmo'].get('objectives'):
                home_content['vmo']['objectives'] = default_content['vmo']['objectives']
        
        # Ensure programme section exists before rendering
        if 'programme' not in home_content or not home_content['programme']:
            home_content['programme'] = {
                'title': 'Final Conference Programme',
                'file_url': '',
                'file_size': '',
                'updated_at': '',
                'visible': True
            }
        else:
            home_content['programme'].setdefault('visible', True)

        if 'associates' not in home_content:
            home_content['associates'] = []
        if 'downloads' not in home_content:
            home_content['downloads'] = []
        
        if 'footer' not in home_content:
            home_content['footer'] = {}
        home_content['footer'].setdefault('contact_email', '')
        home_content['footer'].setdefault('contact_phone', '')
        home_content['footer'].setdefault('address', '')
        home_content['footer'].setdefault('copyright', '')
        if 'social_media' not in home_content['footer']:
            home_content['footer']['social_media'] = {}
        home_content['footer']['social_media'].setdefault('facebook', '')
        home_content['footer']['social_media'].setdefault('twitter', '')
        home_content['footer']['social_media'].setdefault('linkedin', '')
        
        # Get available conferences for selection
        available_conferences = {}
        try:
            conferences = get_all_conferences()
            if conferences:
                # Filter to get upcoming/active conferences, prioritizing 2026
                for conf_id, conf_data in conferences.items():
                    if conf_data and conf_data.get('basic_info'):
                        basic_info = conf_data['basic_info']
                        year = basic_info.get('year')
                        status = basic_info.get('status', '').lower()
                        # Include upcoming/active conferences, prioritizing 2026
                        if year and (status in ['upcoming', 'active'] or year >= 2026):
                            available_conferences[conf_id] = {
                                'id': conf_id,
                                'name': basic_info.get('name', ''),
                                'theme': basic_info.get('theme', ''),
                                'year': year,
                                'start_date': basic_info.get('start_date', ''),
                                'end_date': basic_info.get('end_date', ''),
                                'location': basic_info.get('location', ''),
                                'description': basic_info.get('description', '')
                            }
            
            # Sort by year (2026 first, then others)
            sorted_conferences = dict(sorted(available_conferences.items(), 
                                            key=lambda x: (x[1]['year'] != 2026, x[1]['year'])))
        except Exception as e:
            print(f"Error loading conferences for dropdown: {e}")
            import traceback
            traceback.print_exc()
            sorted_conferences = {}
        
        return render_template('admin/home_content.html', 
                             home_content=home_content,
                             available_conferences=sorted_conferences)

    except Exception as e:
        print(f"Error in admin_home_content: {str(e)}")
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'error': str(e)})
        flash('Error loading home content', 'error')
        # Provide default structure even on error
        fallback_content = {
            'welcome': {'title': '', 'subtitle': '', 'conference_date': '', 'message': '', 'subtitle_marquee': False},
            'hero': {'images': [], 'conference': {'name': '', 'date': '', 'time': '', 'city': '', 'highlights': '', 'show_countdown': False}},
            'vmo': {'vision': '', 'mission': '', 'objectives': ''},
            'programme': {'title': 'Final Conference Programme', 'file_url': '', 'file_size': '', 'updated_at': '', 'visible': False},
            'associates': [],
            'downloads': [],
            'footer': {'contact_email': '', 'contact_phone': '', 'address': '', 'copyright': '', 'social_media': {'facebook': '', 'twitter': '', 'linkedin': ''}}
        }
        return render_template('admin/home_content.html', home_content=fallback_content)

# Add to admin_required routes list in base_admin.html
# Add this to ensure session persistence (only require Secure cookie in production HTTPS)
app.config['SESSION_COOKIE_SECURE'] = (os.environ.get('FLASK_ENV') == 'production')
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(minutes=60)

@app.before_request
def before_request():
    if current_user.is_authenticated:
        session.permanent = True  # Make session permanent
        app.permanent_session_lifetime = timedelta(minutes=60)

@app.route('/admin/design', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_design():
    if request.method == 'POST':
        try:
            # Handle theme colors
            theme_data = {
                'primary_color': request.form.get('primary_color', DEFAULT_THEME['primary_color']),
                'secondary_color': request.form.get('secondary_color', DEFAULT_THEME['secondary_color']),
                'accent_color': request.form.get('accent_color', DEFAULT_THEME['accent_color']),
                'text_color': request.form.get('text_color', DEFAULT_THEME['text_color']),
                'background_color': request.form.get('background_color', DEFAULT_THEME['background_color']),
                'header_background': request.form.get('header_background', DEFAULT_THEME['header_background']),
                'footer_background': request.form.get('footer_background', DEFAULT_THEME['footer_background']),
                'hero_text_color': request.form.get('hero_text_color', DEFAULT_THEME['hero_text_color']),
                'subtitle_marquee': 'subtitle_marquee' in request.form
            }
            
            # Save theme data to Firebase
            design_ref = db.reference('site_design')
            design_ref.set(theme_data)
            
            flash('Site design updated successfully!', 'success')
            return redirect(url_for('admin_design'))
            
        except Exception as e:
            flash(f'Error updating site design: {str(e)}', 'error')
            return redirect(url_for('admin_design'))
    
    return render_template('admin/design.html', site_design=get_site_design())

@app.route('/downloads')
def downloads():
    try:
        # Get downloads from Firebase
        downloads_ref = db.reference('downloads')
        downloads_data = downloads_ref.get()
        
        # Organize downloads by category
        organized_downloads = {}
        if downloads_data:
            for key, item in downloads_data.items():
                category = item.get('category', 'General')
                if category not in organized_downloads:
                    organized_downloads[category] = []
                
                # Ensure all required fields are present
                download_item = {
                    'id': key,
                    'title': item.get('title', 'Untitled'),
                    'description': item.get('description', ''),
                    'type': item.get('type', 'file'),
                    'size': item.get('file_size', ''),
                    'url': item.get('file_url', '#')
                }
                organized_downloads[category].append(download_item)
        
        return render_template('user/conference/downloads.html', 
                             downloads=organized_downloads,
                             site_design=get_site_design())
    except Exception:
        flash('Error loading downloads.', 'error')
        return render_template('user/conference/downloads.html', 
                             downloads={},
                             site_design=get_site_design())

@app.route('/admin/about-content', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_about_content():
    try:
        if request.method == 'POST':
            # Handle committee member images
            committee = []
            committee_roles = request.form.getlist('committee_roles[]')
            committee_names = request.form.getlist('committee_names[]')
            committee_affiliations = request.form.getlist('committee_affiliations[]')
            committee_expertise = request.form.getlist('committee_expertise[]')
            committee_existing_images = request.form.getlist('committee_existing_images[]')
            
            # Create upload directory if it doesn't exist
            os.makedirs(os.path.join(app.static_folder, 'uploads', 'committee'), exist_ok=True)
            
            for i in range(len(committee_roles)):
                # Safely handle expertise field
                expertise_str = committee_expertise[i] if i < len(committee_expertise) else ''
                if isinstance(expertise_str, list):
                    expertise_list = expertise_str
                else:
                    expertise_list = [exp.strip() for exp in str(expertise_str).split(',') if exp.strip()]
                
                member = {
                    'role': committee_roles[i] if i < len(committee_roles) else '',
                    'name': committee_names[i] if i < len(committee_names) else '',
                    'affiliation': committee_affiliations[i] if i < len(committee_affiliations) else '',
                    'expertise': expertise_list,
                    'image': committee_existing_images[i] if i < len(committee_existing_images) else ''
                }
                
                # Check for new image upload
                image_key = f'committee_image_{i}'
                if image_key in request.files:
                    file = request.files[image_key]
                    if file and file.filename and allowed_image_file(file.filename):
                        # Generate unique filename
                        filename = secure_filename(file.filename)
                        unique_filename = f"committee_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{i}.{filename.rsplit('.', 1)[1].lower()}"
                        
                        # Save the file
                        file_path = os.path.join(app.static_folder, 'uploads', 'committee', unique_filename)
                        file.save(file_path)
                        
                        # Update member image path
                        member['image'] = f"/static/uploads/committee/{unique_filename}"
                
                committee.append(member)

            # Validate required fields
            overview_title = request.form.get('overview_title', '').strip()
            overview_description = request.form.get('overview_description', '').strip()
            
            if not overview_title:
                flash('Overview title is required', 'error')
                return redirect(url_for('admin_about_content'))
            if not overview_description:
                flash('Overview description is required', 'error')
                return redirect(url_for('admin_about_content'))
            
            about_content = {
                'overview': {
                    'title': overview_title,
                    'description': overview_description,
                    'stats': {
                        'attendees': request.form.get('stats_attendees', '500+').strip() or '500+',
                        'countries': request.form.get('stats_countries', '50+').strip() or '50+',
                        'papers': request.form.get('stats_papers', '200+').strip() or '200+',
                        'speakers': request.form.get('stats_speakers', '30+').strip() or '30+'
                    }
                },
                'objectives': [
                    {
                        'icon': icon.strip(),
                        'title': title.strip(),
                        'description': desc.strip()
                    }
                    for icon, title, desc in zip(
                        request.form.getlist('objective_icons[]'),
                        request.form.getlist('objective_titles[]'),
                        request.form.getlist('objective_descriptions[]')
                    )
                    if icon.strip() or title.strip() or desc.strip()  # Only include non-empty objectives
                ],
                'committee': committee,
                'past_conferences': [
                    {
                        'year': year.strip(),
                        'location': loc.strip(),
                        'highlight': high.strip()
                    }
                    for year, loc, high in zip(
                        request.form.getlist('conference_years[]'),
                        request.form.getlist('conference_locations[]'),
                        request.form.getlist('conference_highlights[]')
                    )
                    if year.strip() or loc.strip() or high.strip()  # Only include non-empty entries
                ],
                'future_conference': {
                    'enabled': False,
                    'year': '',
                    'title': '',
                    'platform': 'Physical',
                    'dates': []
                }
            }
            
            # Handle future conference data
            future_conference_enabled = request.form.get('future_conference_enabled') == 'on'
            if future_conference_enabled:
                # Handle multiple future conferences
                future_conferences = []
                conference_years = request.form.getlist('future_conference_years[]')
                conference_titles = request.form.getlist('future_conference_titles[]')
                conference_platforms = request.form.getlist('future_conference_platforms[]')
                conference_enabled_flags = request.form.getlist('future_conference_individual_enabled[]')
                
                for i in range(len(conference_years)):
                    if i < len(conference_titles) and i < len(conference_platforms):
                        # Handle dates for this specific conference
                        conference_dates = []
                        # Get dates for this specific conference (using indexed naming)
                        dates_key = f'future_conference_dates_{i}[]'
                        months_key = f'future_conference_months_{i}[]'
                        refs_key = f'future_conference_ref_codes_{i}[]'
                        
                        future_dates = request.form.getlist(dates_key)
                        future_months = request.form.getlist(months_key)
                        future_ref_codes = request.form.getlist(refs_key)
                        
                        for j in range(len(future_dates)):
                            if j < len(future_months) and j < len(future_ref_codes):
                                conference_dates.append({
                                    'date': future_dates[j],
                                    'month': future_months[j],
                                    'ref_code': future_ref_codes[j]
                                })
                        
                        # Check if this specific conference is enabled
                        conf_enabled = len(conference_enabled_flags) > i and conference_enabled_flags[i] == 'on'
                        
                        future_conferences.append({
                            'enabled': conf_enabled,
                            'year': conference_years[i],
                            'title': conference_titles[i],
                            'platform': conference_platforms[i],
                            'dates': conference_dates
                        })
                
                about_content['future_conferences'] = {
                    'section_enabled': True,
                    'conferences': future_conferences
                }
            else:
                about_content['future_conferences'] = {
                    'section_enabled': False,
                    'conferences': []
                }
            
            # Save to Firebase
            try:
                db.reference('about_content').set(about_content)
                flash('About page content updated successfully!', 'success')
                logger.info(f"About content updated successfully. Committee members: {len(committee)}, Past conferences: {len(about_content.get('past_conferences', []))}")
            except Exception as e:
                logger.error(f"Error saving about content to Firebase: {str(e)}", exc_info=True)
                flash(f'Error saving content: {str(e)}', 'error')
                return redirect(url_for('admin_about_content'))
            
            return redirect(url_for('admin_about_content'))
            
        # Get existing content
        about_content_raw = db.reference('about_content').get()
        
        # Define default structure
        default_content = {
            'overview': {
                'title': 'About Global Conferences',
                'description': 'Global Conferences brings together leading researchers, practitioners, and industry experts from around the world.',
                'stats': {
                    'attendees': '500+',
                    'countries': '50+',
                    'papers': '200+',
                    'speakers': '30+'
                }
            },
            'objectives': [
                {
                    'icon': 'fa-lightbulb',
                    'title': 'Knowledge Exchange',
                    'description': 'Facilitate the exchange of innovative ideas and research findings'
                },
                {
                    'icon': 'fa-users',
                    'title': 'Networking',
                    'description': 'Create opportunities for networking and collaboration'
                },
                {
                    'icon': 'fa-chart-line',
                    'title': 'Research Impact',
                    'description': 'Showcase cutting-edge research and its potential impact'
                }
            ],
            'committee': [
                {
                    'role': 'Conference Chair',
                    'name': 'Prof. Sarah Johnson',
                    'affiliation': 'Stanford University, USA',
                    'expertise': ['Artificial Intelligence', 'Machine Learning'],
                    'image': ''
                }
            ],
            'past_conferences': [],
            'future_conferences': {
                'section_enabled': False,
                'conferences': []
            }
        }
        
        # Merge with defaults to ensure all required keys exist
        if about_content_raw and isinstance(about_content_raw, dict):
            about_content = {}
            # Deep merge overview
            if 'overview' in about_content_raw and isinstance(about_content_raw['overview'], dict):
                about_content['overview'] = {**default_content['overview'], **about_content_raw['overview']}
                # Merge stats within overview
                if 'stats' in about_content_raw['overview']:
                    about_content['overview']['stats'] = {**default_content['overview']['stats'], **about_content_raw['overview']['stats']}
                else:
                    about_content['overview']['stats'] = default_content['overview']['stats']
            else:
                about_content['overview'] = default_content['overview']
            
            # Use existing or default for other fields
            about_content['objectives'] = about_content_raw.get('objectives', default_content['objectives'])
            # Use database value if it exists (even if empty), otherwise use default (empty array)
            past_confs = about_content_raw.get('past_conferences')
            about_content['past_conferences'] = past_confs if past_confs is not None else default_content['past_conferences']
            about_content['future_conferences'] = about_content_raw.get('future_conferences', default_content['future_conferences'])
            
            # Normalize committee data to ensure expertise is always a list
            committee_raw = about_content_raw.get('committee', default_content['committee'])
            about_content['committee'] = []
            for member in committee_raw:
                if isinstance(member, dict):
                    normalized_member = {
                        'role': member.get('role', ''),
                        'name': member.get('name', ''),
                        'affiliation': member.get('affiliation', ''),
                        'image': member.get('image', '')
                    }
                    # Normalize expertise
                    expertise = member.get('expertise', [])
                    if isinstance(expertise, str):
                        normalized_member['expertise'] = [exp.strip() for exp in expertise.split(',') if exp.strip()]
                    elif isinstance(expertise, list):
                        normalized_member['expertise'] = expertise
                    else:
                        normalized_member['expertise'] = []
                    about_content['committee'].append(normalized_member)
        else:
            about_content = default_content.copy()
        
        return render_template('admin/about_content.html', 
                             about_content=about_content,
                             site_design=get_site_design())
        
    except Exception as e:
        logger.error(f"Error managing about content: {str(e)}", exc_info=True)
        flash(f'Error managing about content: {str(e)}', 'error')
        # Try to return the page with default content on error
        try:
            fallback_content = {
                'overview': {
                    'title': 'About Global Conferences',
                    'description': 'Global Conferences brings together leading researchers, practitioners, and industry experts from around the world.',
                    'stats': {
                        'attendees': '500+',
                        'countries': '50+',
                        'papers': '200+',
                        'speakers': '30+'
                    }
                },
                'objectives': [],
                'committee': [],
                'past_conferences': [],
                'future_conferences': {
                    'section_enabled': False,
                    'conferences': []
                }
            }
            return render_template('admin/about_content.html', 
                                 about_content=fallback_content,
                                 site_design=get_site_design())
        except:
            return redirect(url_for('admin_dashboard'))

def get_registration_fees(conference_id=None):
    """
    Helper function to fetch registration fees from Firebase.
    Returns a dictionary containing registration fee information for the specified conference.
    If conference_id is None, logs a deprecation warning and falls back to root registration_fees.
    """
    try:
        if not conference_id:
            logger.warning("DEPRECATION WARNING: get_registration_fees called without conference_id. Falling back to root node.")
            fees_ref = db.reference('registration_fees')
            fees = fees_ref.get()
            if fees:
                return fees
        else:
            fees_ref = db.reference(f'conferences/{conference_id}/registration_fees')
            fees = fees_ref.get()
            if fees:
                return fees

        # Fallback to root registration_fees if conference-specific fees not found
        if conference_id:
            root_fees = db.reference('registration_fees').get()
            if root_fees:
                return root_fees

        # Return default structure if no fees exist anywhere
        global_payment = db.reference('global_settings/payment_details').get() or {}
        return {
            'currency': {
                'code': 'ZAR',
                'symbol': 'R'
            },
            'early_bird': {
                'enabled': False,
                'deadline': '',
                'seats': {
                    'total': 100,
                    'remaining': 100,
                    'show_remaining': True
                },
                'fees': {
                    'student_author': 0,
                    'regular_author': 0,
                    'physical_delegate': 0,
                    'listener': 0
                },
                'benefits': []
            },
            'regular': {
                'deadline': '',
                'fees': {
                    'student_author': 0,
                    'regular_author': 0,
                    'physical_delegate': 0,
                    'listener': 0
                },
                'benefits': []
            },
            'late': {
                'deadline': '',
                'fees': {
                    'student_author': 0,
                    'regular_author': 0,
                    'physical_delegate': 0,
                    'listener': 0
                },
                'benefits': []
            },
            'additional_items': {
                'extra_paper': {
                    'enabled': False,
                    'fee': 0,
                    'description': 'Submit an additional paper',
                    'virtual_eligible': True
                },
                'workshop': {
                    'enabled': False,
                    'fee': 0,
                    'description': 'Attend the conference workshop',
                    'virtual_eligible': True
                },
                'banquet': {
                    'enabled': False,
                    'fee': 0,
                    'description': 'Join the conference banquet',
                    'virtual_eligible': False
                }
            },
            'payment_details': global_payment
        }
    except Exception as e:
        print(f"Error in get_registration_fees: {e}")
        return {}
        
        # Ensure the fees structure is correct
        if 'currency' not in fees:
            fees['currency'] = {
                'code': 'ZAR',
                'symbol': 'R'
            }
        
        # Ensure each period has the correct structure
        for period in ['early_bird', 'early', 'regular', 'late']:
            if period in fees:
                if 'fees' not in fees[period]:
                    fees[period]['fees'] = {}
                
                # Ensure all registration types have a fee
                for reg_type in ['student_author', 'regular_author', 'physical_delegate', 'listener']:
                    if reg_type not in fees[period]['fees']:
                        fees[period]['fees'][reg_type] = 0
                
                # Ensure benefits list exists
                if 'benefits' not in fees[period]:
                    fees[period]['benefits'] = []
                
                # Ensure early bird has seats info
                if period == 'early_bird':
                    if 'seats' not in fees[period]:
                        fees[period]['seats'] = {
                            'total': 100,
                            'remaining': 100,
                            'show_remaining': True
                        }
        
        # Ensure additional items structure is correct
        if 'additional_items' not in fees:
            fees['additional_items'] = {
                'extra_paper': {
                    'enabled': False,
                    'fee': 0,
                    'description': 'Submit an additional paper',
                    'virtual_eligible': True
                },
                'workshop': {
                    'enabled': False,
                    'fee': 0,
                    'description': 'Attend the conference workshop',
                    'virtual_eligible': True
                },
                'banquet': {
                    'enabled': False,
                    'fee': 0,
                    'description': 'Join the conference banquet',
                    'virtual_eligible': False
                }
            }
        else:
            # Ensure each additional item has the correct structure
            for item in ['extra_paper', 'workshop', 'banquet']:
                if item not in fees['additional_items']:
                    fees['additional_items'][item] = {
                        'enabled': False,
                        'fee': 0,
                        'description': '',
                        'virtual_eligible': item != 'banquet'
                    }
                else:
                    if 'virtual_eligible' not in fees['additional_items'][item]:
                        fees['additional_items'][item]['virtual_eligible'] = item != 'banquet'
        
        return fees
    except Exception as e:
        print(f"Error fetching registration fees: {str(e)}")
        return None

def get_current_registration_period():
    """
    Determines the current registration period based on deadlines.
    Returns: 'early_bird', 'regular', 'late', or 'closed'
    """
    try:
        fees = get_registration_fees()
        if not fees:
            return 'closed'

        current_date = datetime.now().date()
        has_valid_deadline = False
        
        # Check Early Bird period
        if fees.get('early_bird', {}).get('enabled'):
            early_bird_deadline_str = fees['early_bird'].get('deadline', '').strip()
            if early_bird_deadline_str:
                try:
                    early_bird_deadline = datetime.strptime(early_bird_deadline_str, '%Y-%m-%d').date()
                    has_valid_deadline = True
                    if current_date <= early_bird_deadline:
                        # Check if seats are available
                        seats = fees['early_bird'].get('seats', {})
                        if seats.get('remaining', 0) > 0:
                            return 'early_bird'
                except (ValueError, TypeError):
                    pass
                
        # Check Regular period
        regular_deadline_str = fees.get('regular', {}).get('deadline', '').strip()
        if regular_deadline_str:
            try:
                regular_deadline = datetime.strptime(regular_deadline_str, '%Y-%m-%d').date()
                has_valid_deadline = True
                if current_date <= regular_deadline:
                    return 'regular'
            except (ValueError, TypeError):
                pass
                
        # Check Late period
        late_deadline_str = fees.get('late', {}).get('deadline', '').strip()
        if late_deadline_str:
            try:
                late_deadline = datetime.strptime(late_deadline_str, '%Y-%m-%d').date()
                has_valid_deadline = True
                if current_date <= late_deadline:
                    return 'late'
            except (ValueError, TypeError):
                pass
        
        # If no valid deadlines are set, default to 'regular' period
        # This allows registration even when deadlines aren't configured
        if not has_valid_deadline:
            # Check if regular period has fees configured
            if fees.get('regular', {}).get('fees'):
                return 'regular'
            # Otherwise check if any period has fees
            for period in ['early_bird', 'early', 'regular', 'late']:
                if fees.get(period, {}).get('fees'):
                    return period if period != 'early_bird' or fees.get('early_bird', {}).get('enabled') else 'regular'
        
        # If all deadlines have passed but fees exist, still allow 'regular' registration
        # This prevents closing registration prematurely
        if fees.get('regular', {}).get('fees'):
            return 'regular'
        
        return 'closed'
    except Exception as e:
        print(f"Error determining registration period: {str(e)}")
        import traceback
        traceback.print_exc()
        # Fallback to 'regular' if fees exist
        fees = get_registration_fees()
        if fees and fees.get('regular', {}).get('fees'):
            return 'regular'
        return 'closed'

def format_currency(amount, currency_info):
    """
    Formats the amount according to currency settings
    """
    try:
        if not amount:
            return "0.00"
            
        symbol = currency_info.get('symbol', 'R')
        position = currency_info.get('position', 'before')
        
        formatted_amount = f"{float(amount):,.2f}"
        
        if position == 'before':
            return f"{symbol} {formatted_amount}"
        else:
            return f"{formatted_amount} {symbol}"
    except Exception as e:
        print(f"Error formatting currency: {str(e)}")
        return str(amount)

def save_payment_proof(file):
    """Save payment proof file to Firebase Storage and return file data"""
    if not file:
        return None
        
    try:
        # Initialize Firebase Storage
        bucket = firebase_admin.storage.bucket()
        
        # Generate unique filename
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        original_filename = secure_filename(file.filename)
        unique_filename = f"payment_proofs/{timestamp}_{original_filename}"
        
        # Create blob and upload file
        blob = bucket.blob(unique_filename)
        blob.upload_from_string(
            file.read(),
            content_type=file.content_type
        )
        
        # Make the file publicly accessible
        blob.make_public()
        
        # Return file data
        return {
            'url': blob.public_url,
            'filename': original_filename,
            'path': unique_filename,
            'type': file.content_type,
            'size': blob.size
        }
    except Exception as e:
        print(f"Error saving payment proof: {str(e)}")
        return None

@app.route('/registration-form', methods=['GET', 'POST'])
@login_required
def registration_form():
    """
    Legacy registration form route - now redirects to main registration page
    All registrations now use the iKhokha payment gateway flow
    """
    # Redirect to the main registration page which has the new payment flow
    return redirect(url_for('registration'))

@app.route('/admin/author-guidelines', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_author_guidelines():
    try:
        # Get existing guidelines from Firebase
        guidelines_ref = db.reference('author_guidelines')
        guidelines = guidelines_ref.get()

        if request.method == 'POST':
            # Update guidelines
            new_guidelines = {
                'abstract_guidelines': request.form.get('abstract_guidelines', ''),
                'paper_guidelines': request.form.get('paper_guidelines', ''),
                'oral_guidelines': request.form.get('oral_guidelines', ''),
                'virtual_guidelines': request.form.get('virtual_guidelines', ''),
                'invitation_letter': request.form.get('invitation_letter', '')
            }

            # Handle template file uploads (Firebase Storage)
            if 'abstract_template' in request.files:
                file = request.files['abstract_template']
                if file and file.filename and allowed_file(file.filename):
                    filename = secure_filename(file.filename)
                    unique_filename = f"abstract_template_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{filename}"
                    public_url = upload_guideline_file_and_get_url(file, unique_filename)
                    new_guidelines['abstract_template'] = public_url

            if 'paper_template' in request.files:
                file = request.files['paper_template']
                if file and file.filename and allowed_file(file.filename):
                    filename = secure_filename(file.filename)
                    unique_filename = f"paper_template_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{filename}"
                    public_url = upload_guideline_file_and_get_url(file, unique_filename)
                    new_guidelines['paper_template'] = public_url

            # Preserve existing template files if no new ones were uploaded
            if guidelines:
                if 'abstract_template' in guidelines and 'abstract_template' not in new_guidelines:
                    new_guidelines['abstract_template'] = guidelines['abstract_template']
                if 'paper_template' in guidelines and 'paper_template' not in new_guidelines:
                    new_guidelines['paper_template'] = guidelines['paper_template']

            # Save to Firebase
            guidelines_ref.set(new_guidelines)
            flash('Author guidelines updated successfully!', 'success')
            return redirect(url_for('admin_author_guidelines'))

        return render_template('admin/author_guidelines.html', 
                            guidelines=guidelines,
                            site_design=get_site_design())

    except Exception as e:
        flash(f'Error managing author guidelines: {str(e)}', 'error')
        return redirect(url_for('admin_dashboard'))

@app.route('/uploads/<path:filename>')
def serve_upload(filename):
    try:
        # Security check - prevent directory traversal
        if '..' in filename or filename.startswith('/'):
            return "Access denied", 403
            
        # Split the path to get the upload type (payments, papers, etc.)
        path_parts = filename.split('/')
        if len(path_parts) < 2:
            return "Invalid path", 400
            
        upload_type = path_parts[0]  # e.g., 'payments', 'papers'
        file_name = path_parts[-1]   # the actual filename
        
        # Validate upload type
        valid_upload_types = {'payments', 'papers', 'documents', 'templates', 'hero', 'committee', 'supporters'}
        if upload_type not in valid_upload_types:
            return "Invalid upload type", 400
        
        # Construct the full path relative to static/uploads
        upload_path = os.path.join(app.static_folder, 'uploads', upload_type)
        file_path = os.path.join(upload_path, file_name)
        
        # Security check - ensure file is within allowed directory
        real_path = os.path.realpath(file_path)
        if not real_path.startswith(os.path.realpath(upload_path)):
            return "Access denied", 403
        
        # Check if file exists
        if not os.path.exists(file_path):
            return "File not found", 404
            
        # Set content disposition to force download for certain file types
        download_types = {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.zip'}
        _, ext = os.path.splitext(file_name)
        download = ext.lower() in download_types
        
        return send_from_directory(
            upload_path, 
            file_name,
            as_attachment=download,
            download_name=file_name if download else None
        )
        
    except Exception as e:
        print(f"Error serving file: {str(e)}")
        return "Error accessing file", 500

@app.route('/download-firebase-file')
def download_firebase_file():
    """Download files from Firebase Storage URLs with proper headers"""
    try:
        from urllib.parse import urlparse, unquote
        import requests
        
        file_url = request.args.get('url')
        if not file_url:
            return "No file URL provided", 400
        
        # SECURITY: Strict validation to prevent SSRF attacks
        try:
            parsed_url = urlparse(file_url)
        except Exception:
            return "Invalid URL format", 400
        
        # 1. Only allow HTTPS protocol
        if parsed_url.scheme != 'https':
            return "Only HTTPS URLs are allowed", 400
        
        # 2. Strictly validate the hostname is Firebase Storage
        allowed_domains = [
            'firebasestorage.googleapis.com',
            'storage.googleapis.com'
        ]
        if parsed_url.hostname not in allowed_domains:
            return "Only Firebase Storage URLs are allowed", 400
        
        # 3. Ensure no credentials in URL
        if parsed_url.username or parsed_url.password:
            return "URLs with credentials are not allowed", 400
        
        # 4. Validate path to prevent directory traversal
        if '..' in parsed_url.path or '//' in parsed_url.path:
            return "Invalid path in URL", 400
        
        # Extract filename from URL for download name
        filename = "download"
        if 'guidelines%2F' in file_url:
            filename = unquote(file_url.split('guidelines%2F')[1].split('?')[0])
        elif 'speakers%2F' in file_url:
            filename = unquote(file_url.split('speakers%2F')[1].split('?')[0])
        
        # Sanitize filename to prevent path traversal
        filename = filename.replace('..', '').replace('/', '').replace('\\', '')
        if not filename or filename == '.':
            filename = "download"
        
        # Download the file from Firebase Storage with timeout and redirect disabled
        response = requests.get(
            file_url, 
            stream=True, 
            timeout=30,  # Prevent hanging
            allow_redirects=False  # Prevent redirect-based SSRF
        )
        
        if response.status_code != 200:
            return "File not found", 404
        
        # Create a Flask response with proper headers for download
        from flask import Response
        
        def generate():
            for chunk in response.iter_content(chunk_size=8192):
                yield chunk
        
        # Set headers to force download
        headers = {
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Content-Type': response.headers.get('Content-Type', 'application/octet-stream')
        }
        
        return Response(
            generate(),
            headers=headers,
            status=200
        )
        
    except Exception as e:
        print(f"Error downloading Firebase file: {str(e)}")
        return "Error downloading file", 500

# Admin paper management routes
@app.route('/admin/submissions')
@login_required
@admin_required
def admin_submissions():
    try:
        all_submissions = {}

        # Legacy/global paper submissions
        papers = db.reference('papers').get() or {}
        for paper_id, paper in papers.items():
            if not paper:
                continue
            enriched = dict(paper)
            enriched['_paper_id'] = paper_id
            enriched['_conference_id'] = ''
            enriched['_conference_name'] = 'General Submissions'
            # Strip heavy base64 data for template rendering
            enriched['file_data'] = bool(paper.get('file_data'))
            file_history = paper.get('file_history', []) or []
            if isinstance(file_history, dict):
                file_history = list(file_history.values())
            enriched['file_history'] = [
                {k: v for k, v in entry.items() if k != 'file_data'}
                for entry in file_history
            ]
            all_submissions[f'global::{paper_id}'] = enriched

        # Conference-scoped submissions (new workflow)
        conferences = get_all_conferences()
        for conference_id, conference in conferences.items():
            if not conference:
                continue
            conference_name = conference.get('basic_info', {}).get('name', 'Conference')
            conference_papers = conference.get('paper_submissions', {}) or {}

            for paper_id, paper in conference_papers.items():
                if not paper:
                    continue
                if paper.get('is_deleted') or (paper.get('status') or '').lower() == 'withdrawn':
                    continue
                enriched = dict(paper)
                enriched['_paper_id'] = paper_id
                enriched['_conference_id'] = conference_id
                enriched['_conference_name'] = conference_name
                # Strip heavy base64 data for template rendering
                enriched['file_data'] = bool(paper.get('file_data'))
                file_history = paper.get('file_history', []) or []
                if isinstance(file_history, dict):
                    file_history = list(file_history.values())
                enriched['file_history'] = [
                    {k: v for k, v in entry.items() if k != 'file_data'}
                    for entry in file_history
                ]
                all_submissions[f'{conference_id}::{paper_id}'] = enriched

        # Sort papers by submission date (newest first)
        sorted_papers = dict(sorted(
            all_submissions.items(),
            key=lambda x: x[1].get('submitted_at', ''),
            reverse=True
        ))

        # Calculate per-user submission counts & accepted status per conference
        user_conference_counts = {}  # (user_id, conference_id) -> {count, has_accepted}
        for key, paper in sorted_papers.items():
            user_id = paper.get('user_id') or paper.get('submitted_by') or ''
            conf_id = paper.get('_conference_id', '')
            uc_key = (user_id, conf_id)
            if uc_key not in user_conference_counts:
                user_conference_counts[uc_key] = {'count': 0, 'has_accepted': False}
            user_conference_counts[uc_key]['count'] += 1
            if (paper.get('status') or '').lower() == 'accepted':
                user_conference_counts[uc_key]['has_accepted'] = True

        # Inject counts and linked registration id (for admin reassignment from submissions list)
        for key, paper in sorted_papers.items():
            user_id = paper.get('user_id') or paper.get('submitted_by') or ''
            conf_id = paper.get('_conference_id', '')
            uc_key = (user_id, conf_id)
            info = user_conference_counts.get(uc_key, {'count': 1, 'has_accepted': False})
            paper['_user_submission_count'] = info['count']
            paper['_user_has_accepted'] = info['has_accepted']
            reg_id = (paper.get('registration_id') or '').strip()
            if not reg_id and user_id and conf_id:
                rid, _ = get_user_conference_registration(user_id, conf_id)
                reg_id = (rid or '').strip()
            paper['_registration_id'] = reg_id
        
        return render_template(
            'admin/submissions.html',
            submissions=sorted_papers,
            conferences=get_all_conferences(),
            site_design=get_site_design()
        )
    except Exception as e:
        print(f"Error loading submissions: {str(e)}")
        flash(f'Error loading submissions: {str(e)}', 'error')
        return render_template(
            'admin/submissions.html',
            submissions={},
            conferences=get_all_conferences(),
            site_design=get_site_design()
        )

@app.route('/admin/submissions/download-all')
@login_required
@admin_required
def download_all_submissions():
    try:
        import zipfile
        
        all_submissions = {}

        # 1. Legacy/global paper submissions
        papers = db.reference('papers').get() or {}
        for paper_id, paper in papers.items():
            if not paper:
                continue
            all_submissions[f'global::{paper_id}'] = {
                'paper': paper,
                'paper_id': paper_id,
                'conference_id': ''
            }

        # 2. Conference-scoped submissions
        conferences = get_all_conferences()
        for conference_id, conference in conferences.items():
            if not conference:
                continue
            conference_papers = conference.get('paper_submissions', {}) or {}
            for paper_id, paper in conference_papers.items():
                if not paper or paper.get('is_deleted') or (paper.get('status') or '').lower() == 'withdrawn':
                    continue
                all_submissions[f'{conference_id}::{paper_id}'] = {
                    'paper': paper,
                    'paper_id': paper_id,
                    'conference_id': conference_id
                }

        if not all_submissions:
            flash('No submissions found to download.', 'error')
            return redirect(url_for('admin_submissions'))

        # 3. Create ZIP archive in-memory
        zip_buffer = io.BytesIO()
        added_filenames = set()
        
        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            bucket = storage.bucket()
            for key, data in all_submissions.items():
                paper = data['paper']
                paper_id = data['paper_id']
                file_bytes = None
                
                file_storage_path = paper.get('file_storage_path')
                if file_storage_path:
                    try:
                        blob = bucket.blob(file_storage_path)
                        file_bytes = blob.download_as_bytes()
                    except Exception as storage_err:
                        print(f"Error downloading paper {paper_id} from Firebase Storage: {storage_err}")
                        continue
                else:
                    file_base64 = paper.get('file_data')
                    if not file_base64:
                        continue
                    try:
                        file_bytes = base64.b64decode(file_base64)
                    except Exception as e:
                        print(f"Error decoding file for paper {paper_id}: {str(e)}")
                        continue

                # Get author name
                author_name = "unknown"
                authors = paper.get('authors')
                if authors:
                    if isinstance(authors, list) and len(authors) > 0 and isinstance(authors[0], dict):
                        author_name = authors[0].get('name', 'unknown')
                    elif isinstance(authors, dict):
                        first_author = next(iter(authors.values()), {})
                        if isinstance(first_author, dict):
                            author_name = first_author.get('name', 'unknown')
                elif paper.get('user_email'):
                    author_name = paper.get('user_email').split('@')[0]

                paper_title = paper.get('paper_title', 'untitled')

                # Sanitize components for safe file name in ZIP
                safe_author = secure_filename(author_name) or 'unknown'
                safe_title = secure_filename(paper_title) or 'untitled'
                safe_paper_id = secure_filename(paper_id)

                original_filename = paper.get('file_name', 'paper.pdf')
                _, ext = os.path.splitext(original_filename)
                if not ext or len(ext) > 10:
                    ext = '.pdf'

                zip_filename = f"{safe_author}_{safe_title}_{safe_paper_id}{ext}"
                if len(zip_filename) > 120:
                    name_part = f"{safe_author[:30]}_{safe_title[:50]}_{safe_paper_id}"
                    zip_filename = f"{name_part}{ext}"

                # Ensure unique filename within the archive
                counter = 1
                base_zip_filename = zip_filename
                while zip_filename in added_filenames:
                    name_part, ext_part = os.path.splitext(base_zip_filename)
                    zip_filename = f"{name_part}_{counter}{ext_part}"
                    counter += 1

                added_filenames.add(zip_filename)
                zip_file.writestr(zip_filename, file_bytes)

        if not added_filenames:
            flash('No attachments found with valid file data.', 'error')
            return redirect(url_for('admin_submissions'))

        zip_buffer.seek(0)
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        download_name = f"GIIP_submissions_{timestamp}.zip"

        response = send_file(
            zip_buffer,
            mimetype='application/zip',
            as_attachment=True,
            download_name=download_name,
            max_age=0
        )
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        return response

    except Exception as e:
        print(f"Error bulk downloading papers: {str(e)}")
        flash(f'Error bulk downloading papers: {str(e)}', 'error')
        return redirect(url_for('admin_submissions'))

@app.route('/admin/papers/<paper_id>/delete-attachment', methods=['POST'])
@login_required
@admin_required
def delete_paper_attachment(paper_id):
    try:
        data = request.get_json(silent=True) or {}
        conference_id = (data.get('conference_id') or request.args.get('conference_id') or '').strip()
        
        # Determine paper path in Firebase (conference-scoped or legacy global)
        paper_path = f'conferences/{conference_id}/paper_submissions/{paper_id}' if conference_id else f'papers/{paper_id}'
        paper_ref = db.reference(paper_path)
        paper = paper_ref.get()
        
        if not paper:
            return jsonify({'success': False, 'error': 'Paper not found'}), 404
            
        # Delete from Firebase Storage if present
        bucket = storage.bucket()
        if paper.get('file_storage_path'):
            try:
                blob = bucket.blob(paper['file_storage_path'])
                if blob.exists():
                    blob.delete()
            except Exception as e:
                print(f"Error deleting main storage file: {e}")

        # Delete full paper from Firebase Storage if present
        if paper.get('full_paper_storage_path'):
            try:
                blob = bucket.blob(paper['full_paper_storage_path'])
                if blob.exists():
                    blob.delete()
            except Exception as e:
                print(f"Error deleting full paper storage file: {e}")

        # Update paper to remove file fields (abstract + full paper)
        updates = {
            'file_data': None,
            'file_storage_path': None,
            'file_url': None,
            'full_paper_url': None,
            'full_paper_storage_path': None,
            'full_paper_name': None,
            'full_paper_size': None,
            'full_paper_submitted_at': None,
            'updated_at': datetime.now().isoformat()
        }
        
        # Also clean up file_data/file_storage_path inside historical entries in file_history if they exist
        file_history = paper.get('file_history')
        if file_history:
            if isinstance(file_history, list):
                updated_history = []
                for entry in file_history:
                    if isinstance(entry, dict):
                        entry_copy = dict(entry)
                        entry_copy['file_data'] = None
                        if entry_copy.get('file_storage_path'):
                            try:
                                blob = bucket.blob(entry_copy['file_storage_path'])
                                if blob.exists():
                                    blob.delete()
                            except Exception as e:
                                print(f"Error deleting history storage file: {e}")
                            entry_copy['file_storage_path'] = None
                            entry_copy['file_url'] = None
                        updated_history.append(entry_copy)
                    else:
                        updated_history.append(entry)
                updates['file_history'] = updated_history
            elif isinstance(file_history, dict):
                updated_history = {}
                for k, entry in file_history.items():
                    if isinstance(entry, dict):
                        entry_copy = dict(entry)
                        entry_copy['file_data'] = None
                        if entry_copy.get('file_storage_path'):
                            try:
                                blob = bucket.blob(entry_copy['file_storage_path'])
                                if blob.exists():
                                    blob.delete()
                            except Exception as e:
                                print(f"Error deleting history storage file: {e}")
                            entry_copy['file_storage_path'] = None
                            entry_copy['file_url'] = None
                        updated_history[k] = entry_copy
                    else:
                        updated_history[k] = entry
                updates['file_history'] = updated_history
                
        paper_ref.update(updates)
        
        # Also sync to user submissions index if conference-scoped
        if conference_id and paper.get('user_id'):
            user_submissions_ref = db.reference(f'user_paper_submissions/{paper.get("user_id")}')
            user_submissions = user_submissions_ref.get() or {}
            for submission_id, submission in user_submissions.items():
                if (
                    submission
                    and submission.get('conference_id') == conference_id
                    and submission.get('paper_id') == paper_id
                ):
                    user_submissions_ref.child(submission_id).update({
                        'file_data': None,
                        'file_storage_path': None,
                        'file_url': None,
                        'full_paper_url': None,
                        'full_paper_storage_path': None,
                        'full_paper_name': None,
                        'full_paper_size': None,
                        'full_paper_submitted_at': None,
                        'updated_at': datetime.now().isoformat()
                    })
                    
        return jsonify({'success': True, 'message': 'Attachment successfully deleted.'})
        
    except Exception as e:
        print(f"Error deleting paper attachment: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/admin/submissions/delete-all-attachments', methods=['POST'])
@login_required
@admin_required
def delete_all_attachments():
    try:
        all_papers_refs = []  # List of tuples: (ref, user_id, paper_id, conference_id)
        
        # Legacy/global paper submissions
        papers = db.reference('papers').get() or {}
        for paper_id, paper in papers.items():
            if not paper:
                continue
            ref = db.reference(f'papers/{paper_id}')
            all_papers_refs.append((ref, paper.get('user_id'), paper_id, ''))

        # Conference-scoped submissions
        conferences = get_all_conferences()
        for conference_id, conference in conferences.items():
            if not conference:
                continue
            conference_papers = conference.get('paper_submissions', {}) or {}
            for paper_id, paper in conference_papers.items():
                if not paper or paper.get('is_deleted') or (paper.get('status') or '').lower() == 'withdrawn':
                    continue
                ref = db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}')
                all_papers_refs.append((ref, paper.get('user_id'), paper_id, conference_id))

        if not all_papers_refs:
            return jsonify({'success': False, 'error': 'No submissions found to clean.'}), 404

        count = 0
        bucket = storage.bucket()
        for ref, user_id, paper_id, conference_id in all_papers_refs:
            paper = ref.get()
            if not paper or (not paper.get('file_data') and not paper.get('file_storage_path') and not paper.get('full_paper_storage_path')):
                continue
                
            # Delete abstract from Firebase Storage if present
            if paper.get('file_storage_path'):
                try:
                    blob = bucket.blob(paper['file_storage_path'])
                    if blob.exists():
                        blob.delete()
                except Exception as e:
                    print(f"Error deleting storage file in bulk: {e}")

            # Delete full paper from Firebase Storage if present
            if paper.get('full_paper_storage_path'):
                try:
                    blob = bucket.blob(paper['full_paper_storage_path'])
                    if blob.exists():
                        blob.delete()
                except Exception as e:
                    print(f"Error deleting full paper storage file in bulk: {e}")

            updates = {
                'file_data': None,
                'file_storage_path': None,
                'file_url': None,
                'full_paper_url': None,
                'full_paper_storage_path': None,
                'full_paper_name': None,
                'full_paper_size': None,
                'full_paper_submitted_at': None,
                'updated_at': datetime.now().isoformat()
            }
            
            # Clean history
            file_history = paper.get('file_history')
            if file_history:
                if isinstance(file_history, list):
                    updated_history = []
                    for entry in file_history:
                        if isinstance(entry, dict):
                            entry_copy = dict(entry)
                            entry_copy['file_data'] = None
                            if entry_copy.get('file_storage_path'):
                                try:
                                    blob = bucket.blob(entry_copy['file_storage_path'])
                                    if blob.exists():
                                        blob.delete()
                                except Exception as e:
                                    print(f"Error deleting history storage file in bulk: {e}")
                                entry_copy['file_storage_path'] = None
                                entry_copy['file_url'] = None
                            updated_history.append(entry_copy)
                        else:
                            updated_history.append(entry)
                    updates['file_history'] = updated_history
                elif isinstance(file_history, dict):
                    updated_history = {}
                    for k, entry in file_history.items():
                        if isinstance(entry, dict):
                            entry_copy = dict(entry)
                            entry_copy['file_data'] = None
                            if entry_copy.get('file_storage_path'):
                                try:
                                    blob = bucket.blob(entry_copy['file_storage_path'])
                                    if blob.exists():
                                        blob.delete()
                                except Exception as e:
                                    print(f"Error deleting history storage file in bulk: {e}")
                                entry_copy['file_storage_path'] = None
                                entry_copy['file_url'] = None
                            updated_history[k] = entry_copy
                        else:
                            updated_history[k] = entry
                    updates['file_history'] = updated_history
            
            ref.update(updates)
            
            # Update user submissions index
            if conference_id and user_id:
                user_subs_ref = db.reference(f'user_paper_submissions/{user_id}')
                user_submissions = user_subs_ref.get() or {}
                for sub_key, submission in user_submissions.items():
                    if (
                        submission
                        and submission.get('conference_id') == conference_id
                        and submission.get('paper_id') == paper_id
                    ):
                        user_subs_ref.child(sub_key).update({
                            'file_data': None,
                            'file_storage_path': None,
                            'file_url': None,
                            'full_paper_url': None,
                            'full_paper_storage_path': None,
                            'full_paper_name': None,
                            'full_paper_size': None,
                            'full_paper_submitted_at': None,
                            'updated_at': datetime.now().isoformat()
                        })
            count += 1
            
        return jsonify({
            'success': True,
            'message': f'Successfully deleted attachments from {count} submission(s) to free database space.'
        })
        
    except Exception as e:
        print(f"Error bulk deleting attachments: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/papers/<paper_id>/status', methods=['POST'])
@login_required
@admin_required
def update_paper_status(paper_id):
    try:
        data = request.get_json(silent=True) or {}
        new_status = data.get('status')
        comments = data.get('comments', '')
        conference_id = (data.get('conference_id') or request.args.get('conference_id') or '').strip()
        
        if new_status not in ['accepted', 'rejected', 'revision']:
            return jsonify({'success': False, 'error': 'Invalid status'}), 400

        # Update paper status in Firebase (conference-scoped or legacy global)
        paper_path = f'conferences/{conference_id}/paper_submissions/{paper_id}' if conference_id else f'papers/{paper_id}'
        paper_ref = db.reference(paper_path)
        paper = paper_ref.get()
        
        if not paper:
            return jsonify({'success': False, 'error': 'Paper not found'}), 404
        
        # Update the paper data
        update_data = {
            'status': new_status,
            'review_comments': comments,
            'updated_at': datetime.now().isoformat(),
            'reviewed_by': current_user.email
        }
        
        paper_ref.update(update_data)
        
        # Get updated paper data for email
        updated_paper = paper_ref.get()
        if updated_paper:
            updated_paper['paper_id'] = paper_id
            if conference_id:
                updated_paper['conference_id'] = conference_id

        # Keep user submission index in sync for conference submissions
        if conference_id and paper.get('user_id'):
            user_submissions_ref = db.reference(f'user_paper_submissions/{paper.get("user_id")}')
            user_submissions = user_submissions_ref.get() or {}
            for submission_id, submission in user_submissions.items():
                if (
                    submission
                    and submission.get('conference_id') == conference_id
                    and submission.get('paper_id') == paper_id
                ):
                    user_submissions_ref.child(submission_id).update({
                        'status': new_status,
                        'updated_at': datetime.now().isoformat(),
                        'reviewed_by': current_user.email
                    })

        # Unlock/lock conference payment based on paper review decision
        ensured_registration = None
        if conference_id and paper.get('user_id'):
            registrations = db.reference('registrations').get() or {}
            target_registration_id = (paper.get('registration_id') or '').strip()
            for registration_id, registration in registrations.items():
                if not registration:
                    continue

                if target_registration_id and registration_id != target_registration_id:
                    continue

                if (
                    registration.get('user_id') == paper.get('user_id')
                    and registration.get('conference_id') == conference_id
                    and (registration.get('payment_status') or '').lower() not in ['paid', 'waived']
                ):
                    registration_update = {
                        'paper_submission_id': paper_id,
                        'paper_status': new_status,
                        'payment_unlocked': new_status == 'accepted',
                        'updated_at': datetime.now().isoformat()
                    }

                    if new_status == 'accepted':
                        registration_update['workflow_status'] = 'paper_accepted_payment_unlocked'
                        registration_update['payment_unlocked_at'] = datetime.now().isoformat()
                    elif new_status == 'revision':
                        registration_update['workflow_status'] = 'paper_revision_requested'
                    else:
                        registration_update['workflow_status'] = 'paper_rejected'

                    db.reference(f'registrations/{registration_id}').update(registration_update)

                    # Re-sync pricing to recalculate extra paper fee
                    # (fee is waived when at least one paper is accepted)
                    updated_reg = db.reference(f'registrations/{registration_id}').get() or {}
                    sync_conference_registration_pricing(
                        registration_id=registration_id,
                        registration_data=updated_reg,
                        user_id=paper.get('user_id'),
                        conference_id=conference_id
                    )

            # Legacy conference submissions may not have registration yet.
            # Ensure accepted papers always get a registration so payment can start.
            if new_status == 'accepted':
                ensured_registration_id, ensured_registration, created_registration = ensure_conference_registration_for_accepted_paper(
                    paper.get('user_id'),
                    conference_id,
                    paper_id,
                    updated_paper
                )
                if created_registration and ensured_registration_id:
                    print(
                        f"Auto-created registration {ensured_registration_id} for accepted paper "
                        f"{paper_id} (conference {conference_id})"
                    )
        
        # Send email notification
        try:
            if new_status == 'accepted' and conference_id:
                conference_data = get_conference_data(conference_id) or {}
                # Inject conference_id so PDF/payment links resolve correctly
                conference_data['conference_id'] = conference_id
                if not ensured_registration:
                    linked_registration_id = (
                        (updated_paper or {}).get('registration_id')
                        or (paper or {}).get('registration_id')
                    )
                    if linked_registration_id:
                        ensured_registration = db.reference(f'registrations/{linked_registration_id}').get()

                acceptance_sent = send_acceptance_letter_email(
                    paper_data=updated_paper,
                    conference_data=conference_data,
                    registration_data=ensured_registration,
                    comments=comments
                )

                if not acceptance_sent:
                    email_service.send_paper_status_update(updated_paper, new_status, comments)
            elif new_status == 'rejected':
                conference_data = get_conference_data(conference_id) if conference_id else None
                rejection_sent = send_rejection_letter_email(
                    paper_data=updated_paper,
                    conference_data=conference_data,
                    comments=comments
                )
                if not rejection_sent:
                    email_service.send_paper_status_update(updated_paper, new_status, comments)
            else:
                email_service.send_paper_status_update(updated_paper, new_status, comments)
        except Exception as e:
            print(f"Error sending email notification: {str(e)}")
            # Continue even if email fails
        
        return jsonify({
            'success': True,
            'paper': updated_paper
        })
        
    except Exception as e:
        print(f"Error updating paper status: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/admin/papers/<paper_id>/resend-decision-email', methods=['POST'])
@login_required
@admin_required
def admin_resend_paper_decision_email(paper_id):
    """Resend acceptance letter (accepted + conference) or status email (rejected/revision) without changing DB."""
    try:
        data = request.get_json(silent=True) or {}
        conference_id = (data.get('conference_id') or request.args.get('conference_id') or '').strip()
        paper_path = (
            f'conferences/{conference_id}/paper_submissions/{paper_id}'
            if conference_id
            else f'papers/{paper_id}'
        )
        paper_ref = db.reference(paper_path)
        paper = paper_ref.get()
        if not paper:
            return jsonify({'success': False, 'error': 'Paper not found'}), 404

        updated_paper = dict(paper)
        updated_paper['paper_id'] = paper_id
        if conference_id:
            updated_paper['conference_id'] = conference_id

        status = (updated_paper.get('status') or 'pending').lower()
        comments = (updated_paper.get('review_comments') or '').strip()

        if status == 'pending':
            return jsonify({
                'success': False,
                'error': 'This submission is still under review; resend is only available after a decision.',
            }), 400

        email_sent = False
        if status == 'accepted':
            if conference_id:
                conference_data = get_conference_data(conference_id) or {}
                conference_data['conference_id'] = conference_id
                linked_registration_id = (updated_paper.get('registration_id') or '').strip()
                ensured_registration = None
                if linked_registration_id:
                    ensured_registration = db.reference(
                        f'registrations/{linked_registration_id}'
                    ).get()
                email_sent = send_acceptance_letter_email(
                    paper_data=updated_paper,
                    conference_data=conference_data,
                    registration_data=ensured_registration,
                    comments=comments,
                )
                if not email_sent:
                    email_sent = email_service.send_paper_status_update(
                        updated_paper, 'accepted', comments
                    )
            else:
                email_sent = email_service.send_paper_status_update(
                    updated_paper, 'accepted', comments
                )
        elif status in ('rejected', 'revision'):
            if not comments:
                comments = (
                    'Paper rejected by admin.'
                    if status == 'rejected'
                    else 'Revision requested by admin.'
                )
            email_sent = email_service.send_paper_status_update(
                updated_paper, status, comments
            )
        else:
            return jsonify({'success': False, 'error': 'Unsupported status for resend.'}), 400

        return jsonify({'success': True, 'email_sent': bool(email_sent)})
    except Exception as e:
        print(f"Error resending decision email: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/admin/papers/<paper_id>/comments', methods=['POST'])
@login_required
@admin_required
def save_paper_comments(paper_id):
    try:
        data = request.get_json(silent=True) or {}
        comments = data.get('comments', '')
        conference_id = (data.get('conference_id') or request.args.get('conference_id') or '').strip()
        
        # Update paper comments in Firebase
        paper_path = f'conferences/{conference_id}/paper_submissions/{paper_id}' if conference_id else f'papers/{paper_id}'
        paper_ref = db.reference(paper_path)
        paper = paper_ref.get()
        
        if not paper:
            return jsonify({'success': False, 'error': 'Paper not found'}), 404
        
        # Update the comments and metadata
        update_data = {
            'review_comments': comments,
            'updated_at': datetime.now().isoformat(),
            'reviewed_by': current_user.email
        }
        
        paper_ref.update(update_data)
        
        return jsonify({
            'success': True,
            'paper': paper_ref.get()
        })
        
    except Exception as e:
        print(f"Error saving paper comments: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/test-email')
def test_email():
    """Test email endpoint using Resend"""
    try:
        test_recipient = 'thobanisgabuzam@gmail.com'
        subject = 'Test Email from Global Conferences'
        body = '''
        Dear Thobani,
        
        This is a test email from the Global Conferences system using Resend.
        
        If you received this email, it means the email configuration is working correctly.
        
        Thanks & regards,
        Global Conferences
        '''
        
        # Print debug information
        print("\nResend Settings:")
        print(f"API Key configured: {'Yes' if app.config.get('RESEND_API_KEY') else 'No'}")
        print(f"Default Sender: {app.config.get('MAIL_DEFAULT_SENDER')}")
        
        result = send_email(test_recipient, subject, body)
        
        if result:
            return f'Email sent successfully via Resend! Check your inbox at {test_recipient}'
        else:
            return 'Failed to send email. Check server logs for details.'
    except Exception as e:
        error_msg = f'Error sending email: {str(e)}\n'
        error_msg += f'Type: {type(e).__name__}\n'
        print(error_msg)
        return error_msg

@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    app.logger.debug('Accessing forgot password route')
    try:
        if request.method == 'POST':
            email = request.form.get('email')
            if not email:
                flash('Please enter your email address.', 'error')
                return render_template('user/auth/forgot_password.html', site_design=get_site_design())

            # Check if user exists
            try:
                user = auth.get_user_by_email(email)
            except Exception:
                # Don't reveal if email exists or not for security
                flash('If an account exists with this email, you will receive password reset instructions.', 'info')
                return render_template('user/auth/forgot_password.html', site_design=get_site_design())

            # Generate password reset link
            reset_link = auth.generate_password_reset_link(email)

            # Get user data from database
            user_ref = db.reference(f'users/{user.uid}')
            user_data = user_ref.get()

            if user_data:
                # Send password reset email
                email_service.send_password_reset_email(user_data, reset_link)
                flash('Password reset instructions have been sent to your email.', 'success')
            else:
                flash('Error retrieving user data.', 'error')

            return redirect(url_for('login'))

        return render_template('user/auth/forgot_password.html', site_design=get_site_design())
    except Exception as e:
        app.logger.error(f'Error in forgot_password route: {str(e)}')
        raise

@app.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    # Handle the actual password reset after user clicks email link
    try:
        mode = request.args.get('mode')
        oobCode = request.args.get('oobCode')
        
        if mode != 'resetPassword' or not oobCode:
            flash('Invalid password reset link.', 'error')
            return redirect(url_for('login'))

        if request.method == 'POST':
            new_password = request.form.get('password')
            confirm_password = request.form.get('confirm_password')

            if new_password != confirm_password:
                flash('Passwords do not match.', 'error')
                return render_template('user/auth/reset_password.html', 
                                    oobCode=oobCode,
                                    site_design=get_site_design())

            # Verify and update password
            try:
                auth.verify_password_reset_code(oobCode)
                auth.confirm_password_reset(oobCode, new_password)
                flash('Password has been reset successfully. Please login with your new password.', 'success')
                return redirect(url_for('login'))
            except Exception:
                flash('Error resetting password. The link may have expired.', 'error')
                return redirect(url_for('forgot_password'))

        return render_template('user/auth/reset_password.html', 
                             oobCode=oobCode,
                             site_design=get_site_design())

    except Exception as e:
        flash(f'Error processing password reset: {str(e)}', 'error')
        return redirect(url_for('login'))

## Email settings removed - Resend works automatically with API key from environment

@app.route('/contact', methods=['GET', 'POST'])
def contact():
    if request.method == 'POST':
        try:
            # Get form data
            name = request.form.get('name')
            email = request.form.get('email')
            subject = request.form.get('subject')
            message = request.form.get('message')

            # Validate required fields
            if not all([name, email, subject, message]):
                flash('Please fill in all required fields.', 'error')
                return redirect(url_for('contact'))

            # Save submission to Firebase
            submission = {
                'name': name,
                'email': email,
                'subject': subject,
                'message': message,
                'submitted_at': datetime.now().isoformat()
            }
            submissions_ref = db.reference('contact_submissions')
            submissions_ref.push(submission)
            
            # Get email settings
            settings_ref = db.reference('contact_email_settings')
            email_settings = settings_ref.get()
            
            if email_settings and email_settings.get('email'):
                # Send notification to admin
                admin_subject = f'New Contact Form Submission: {subject}'
                admin_body = f'''New contact form submission received:

From: {name} <{email}>
Subject: {subject}

Message:
{message}'''
                
                email_service.send_email(
                    to=email_settings['email'],
                    subject=admin_subject,
                    body=admin_body
                )
                
                # Send auto-reply if configured
                if email_settings.get('auto_reply'):
                    email_service.send_email(
                        to=email,
                        subject='Thank you for contacting us',
                        body=email_settings['auto_reply']
                    )
            
            flash('Your message has been sent successfully!', 'success')
            return redirect(url_for('contact'))

        except Exception as e:
            flash(f'Error sending message: {str(e)}', 'error')
            return redirect(url_for('contact'))
    
    # GET request - load page settings
    try:
        settings_ref = db.reference('contact_page_settings')
        page_settings = settings_ref.get()
    except Exception as e:
        flash(f'Error loading page settings: {str(e)}', 'warning')
        page_settings = None
    
    site_design = get_site_design()
    return render_template('user/contact.html', 
                         page_settings=page_settings,
                         site_design=site_design)

@app.route('/submit', methods=['GET', 'POST'])
@login_required
def submit_paper():
    if request.method == 'GET':
        return render_template('submit.html', site_design=get_site_design())
        
    try:
        # Get form data
        data = request.form.to_dict()
        files = request.files
        
        # Process authors from form data
        authors = []
        author_index = 0
        while True:
            author_name = data.get(f'authors[{author_index}][name]')
            author_email = data.get(f'authors[{author_index}][email]')
            author_institution = data.get(f'authors[{author_index}][institution]')
            
            if not author_name:  # No more authors
                break
                
            if author_name and author_email and author_institution:
                authors.append({
                    'name': author_name,
                    'email': author_email,
                    'institution': author_institution
                })
            author_index += 1
        
        if not authors:
            flash('At least one author is required', 'error')
            return redirect(url_for('submit'))
        
        # Process paper file
        if 'paper_file' not in files:
            flash('Paper file is required', 'error')
            return redirect(url_for('submit'))
            
        paper_file = files['paper_file']
        if not paper_file.filename:
            flash('Paper file is required', 'error')
            return redirect(url_for('submit'))
            
        # Check file type
        if not allowed_abstract_file(paper_file.filename):
            flash('Invalid file type. Allowed types: PDF, Word documents (.doc, .docx), and equivalents (.odt, .rtf)', 'error')
            return redirect(url_for('submit'))
        
        # Read file data
        file_data = paper_file.read()

        paper_file_ct = paper_file.content_type
        if not paper_file_ct or paper_file_ct == 'application/octet-stream':
            guessed_ct, _ = mimetypes.guess_type(paper_file.filename)
            paper_file_ct = guessed_ct or 'application/octet-stream'
        
        # Create paper submission data
        paper_data = {
            'paper_title': data.get('paper_title'),
            'paper_abstract': data.get('paper_abstract'),
            'research_area': data.get('research_area'),
            'presentation_type': data.get('presentation_type'),
            'keywords': [k.strip() for k in data.get('keywords', '').split(',') if k.strip()],
            'authors': authors,
            'file_data': None,
            'file_name': secure_filename(paper_file.filename),
            'file_type': paper_file_ct,
            'file_size': len(file_data),
            'status': 'pending',
            'submitted_at': datetime.utcnow().isoformat(),
            'submitted_by': current_user.email,
            'user_id': current_user.id,
            'review_comments': None,
            'reviewed_by': None,
            'updated_at': None
        }
        
        # Debug print
        print("Saving paper data:", {k: v for k, v in paper_data.items() if k != 'file_data'})
        
        # Save to Firebase Realtime Database
        papers_ref = db.reference('papers')
        new_paper = papers_ref.push(paper_data)
        paper_id = new_paper.key
        
        # Upload to Firebase Storage
        try:
            bucket = storage.bucket()
            storage_path = f"papers/global/{paper_id}/{secure_filename(paper_file.filename)}"
            blob = bucket.blob(storage_path)
            blob.upload_from_string(file_data, content_type=paper_file_ct)
            blob.make_public()
            
            # Update database with storage details
            new_paper.update({
                'file_storage_path': storage_path,
                'file_url': blob.public_url
            })
        except Exception as storage_err:
            print(f"Error uploading paper to Firebase Storage: {str(storage_err)}")
            new_paper.delete()
            raise Exception(f"Failed to upload paper file to storage: {str(storage_err)}")
        
        # Add reference to user's papers
        user_papers_ref = db.reference(f'users/{current_user.id}/papers/{paper_id}')
        user_papers_ref.set(True)
        
        # Send confirmation email
        try:
            send_submission_confirmation_email(
                authors[0]['email'],
                paper_data['paper_title'],
                new_paper.key
            )
        except Exception as e:
            print(f"Error sending confirmation email: {str(e)}")

        # Notify admin emails of new submission
        try:
            admin_emails = get_submission_notification_emails()
            if admin_emails:
                email_service.send_submission_notification_to_admins(admin_emails, {
                    'paper_title': paper_data['paper_title'],
                    'paper_id': new_paper.key,
                    'conference_name': 'Global Conferences',
                    'authors': authors,
                    'submitter_email': current_user.email,
                    'presentation_type': paper_data.get('presentation_type', '')
                })
        except Exception as e:
            print(f"Error sending submission notification to admins: {str(e)}")
        
        flash('Paper submitted successfully!', 'success')
        return redirect(url_for('dashboard'))
        
    except Exception as e:
        print(f"Error submitting paper: {str(e)}")
        flash(f'Error submitting paper: {str(e)}', 'error')
        return redirect(url_for('submit'))

def send_submission_confirmation_email(email, paper_title, submission_id):
    subject = 'Global Conferences Paper Submission Confirmation'
    body = f"""Dear Author,

Thank you for submitting your paper to Global Conferences.

Submission Details:
Title: {paper_title}
Submission ID: {submission_id}

Your paper has been received and will be reviewed by our committee. You will be notified of any updates regarding your submission.

Thanks & regards,
Global Conferences
"""
    send_email(email, subject, body)

@app.route('/admin/get-email-settings')
@login_required
@admin_required
def get_email_settings():
    """Return email sender info for UI display - Resend handles actual sending"""
    try:
        sender = app.config.get('MAIL_DEFAULT_SENDER', 'Global Conferences <noreply@globalconferences.co.za>')
        return jsonify({
            'success': True,
            'sender': sender
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        })

def process_hero_images(request):
    """Process hero images from the form submission"""
    try:
        hero_images = []
        bucket = storage.bucket()

        # Get current hero images from database
        content_ref = db.reference('home_content')
        current_content = content_ref.get() or {}
        current_hero_images = current_content.get('hero', {}).get('images', [])

        # Handle deleted images first
        deleted_images = request.form.getlist('deleted_hero_images[]')
        print(f"Processing {len(deleted_images)} deleted hero images")
        
        for image_url in deleted_images:
            try:
                print(f"Deleting hero image: {image_url}")
                # Extract blob path from URL
                blob_path = image_url.split('/o/')[1].split('?')[0]
                blob_path = blob_path.replace('%2F', '/')
                blob = bucket.blob(blob_path)
                if blob.exists():
                    blob.delete()
                    print(f"Successfully deleted hero image: {blob_path}")
            except Exception as e:
                print(f"Error deleting hero image: {str(e)}")

        # Keep existing images that weren't deleted
        for image in current_hero_images:
            if image['url'] not in deleted_images:
                hero_images.append(image)

        # Process new hero images
        if 'hero_images' in request.files:
            files = request.files.getlist('hero_images')
            print(f"Processing {len(files)} new hero images")
            
            for file in files:
                try:
                    if file and file.filename:
                        print(f"Processing hero image: {file.filename}")
                        
                        # Validate image with hero type
                        validate_image(file, image_type='hero')
                        
                        # Generate unique filename
                        original_filename = secure_filename(file.filename)
                        ext = os.path.splitext(original_filename)[1].lower()
                        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                        unique_id = str(uuid.uuid4())[:8]
                        
                        # Use dedicated path for hero images
                        unique_filename = f"content/hero_images/{timestamp}_{unique_id}{ext}"
                        print(f"Generated unique filename: {unique_filename}")
                        
                        # Create a new blob
                        blob = bucket.blob(unique_filename)
                        
                        # Set content type and metadata
                        content_type = mimetypes.guess_type(original_filename)[0] or 'image/jpeg'
                        blob.content_type = content_type
                        blob.metadata = {
                            'optimized': 'false',
                            'originalName': original_filename,
                            'timestamp': timestamp,
                            'type': 'hero_image'
                        }
                        
                        # Compress image if needed (1MB for hero images)
                        file.seek(0)  # Reset file pointer
                        img_data = compress_image(file, max_size_kb=1000)  # 1MB for hero images
                        
                        # Upload the file with metadata
                        blob.upload_from_string(
                            img_data,
                            content_type=content_type
                        )
                        
                        # Make the blob publicly accessible
                        blob.make_public()
                        
                        # Get the public URL
                        public_url = blob.public_url
                        
                        # Add to hero images list
                        hero_images.append({
                            'url': public_url,
                            'alt': original_filename,
                            'filename': unique_filename
                        })
                        
                        print(f"Successfully uploaded hero image: {public_url}")
                        
                except Exception as e:
                    print(f"Error processing hero image {file.filename}: {str(e)}")
                    continue

        print(f"Final count of hero images: {len(hero_images)}")
        return hero_images

    except Exception as e:
        print(f"Error in process_hero_images: {str(e)}")
        raise e

def process_downloads_data(request):
    """Process and save downloads data from form data"""
    downloads = []
    
    # Process existing downloads
    existing_ids = request.form.getlist('download_ids[]')
    existing_titles = request.form.getlist('download_titles[]')
    existing_descriptions = request.form.getlist('download_descriptions[]')
    existing_formats = request.form.getlist('download_formats[]')
    existing_files = request.form.getlist('download_existing_files[]')
    
    for i in range(len(existing_titles)):
        if existing_titles[i].strip():  # Only process if title exists
            download_id = existing_ids[i] if i < len(existing_ids) else f'new_{i}'
            download_format = existing_formats[i] if i < len(existing_formats) else 'Other'
            
            download_data = {
                'id': download_id,
                'title': existing_titles[i],
                'description': existing_descriptions[i] if i < len(existing_descriptions) else '',
                'format': download_format,
                'file_url': existing_files[i] if i < len(existing_files) and existing_files[i] else None,
                'file_type': '',  # Will be updated if file is uploaded
                'file_size': '',  # Will be updated if file is uploaded
                'updated_at': datetime.now().isoformat()
            }
            
            # Handle new file upload for existing download
            file_key = f'download_file_{download_id}'
            if file_key in request.files:
                file = request.files[file_key]
                if file and file.filename and allowed_file(file.filename):
                    try:
                        filename = secure_filename(file.filename)
                        file_extension = filename.rsplit('.', 1)[1].lower()
                        
                        # Calculate file size
                        file.seek(0, 2)  # Seek to end
                        file_size_bytes = file.tell()
                        file.seek(0)  # Reset file pointer
                        
                        if file_size_bytes < 1024 * 1024:  # Less than 1MB
                            file_size_formatted = f"{file_size_bytes / 1024:.1f} KB"
                        else:  # 1MB or larger
                            file_size_formatted = f"{file_size_bytes / (1024 * 1024):.1f} MB"
                        
                        # Try Firebase Storage with better error handling
                        try:
                            # Create unique filename with timestamp
                            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                            firebase_filename = f"downloads/templates/{timestamp}_{filename}"
                            
                            # Use the correct bucket name
                            bucket = storage.bucket('giir-66ae6.firebasestorage.app')
                            print(f"Using Firebase Storage bucket: {bucket.name}")
                            
                            # Create blob
                            blob = bucket.blob(firebase_filename)
                            
                            # Set content type based on file extension
                            content_type_map = {
                                'pdf': 'application/pdf',
                                'doc': 'application/msword',
                                'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                                'xls': 'application/vnd.ms-excel',
                                'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                                'ppt': 'application/vnd.ms-powerpoint',
                                'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
                                'zip': 'application/zip',
                                'tex': 'text/plain',
                                'txt': 'text/plain'
                            }
                            content_type = content_type_map.get(file_extension, 'application/octet-stream')
                            
                            # Upload file with metadata
                            file.seek(0)  # Reset file pointer
                            blob.upload_from_file(
                                file, 
                                content_type=content_type
                            )
                            
                            # Make blob publicly accessible
                            blob.make_public()
                            
                            # Get the public URL
                            file_url = blob.public_url
                            
                            # Update download data
                            download_data.update({
                                'file_url': file_url,
                                'file_type': file_extension,
                                'file_size': file_size_formatted,
                                'firebase_path': firebase_filename
                            })
                            
                            print(f"Successfully uploaded template file to Firebase Storage: {firebase_filename}")
                            print(f"Public URL: {file_url}")
                            
                        except Exception as storage_error:
                            print(f"Firebase Storage error: {str(storage_error)}")
                            print(f"Error type: {type(storage_error).__name__}")
                            
                            # Provide helpful error message
                            error_msg = str(storage_error).lower()
                            if 'bucket does not exist' in error_msg or '404' in error_msg:
                                print("SOLUTION: Please enable Firebase Storage in your Firebase Console:")
                                print("1. Go to https://console.firebase.google.com/")
                                print("2. Select your project (giir-66ae6)")
                                print("3. Go to Storage in the left menu")
                                print("4. Click 'Get started' to enable Firebase Storage")
                                print("5. Choose your storage location and security rules")
                            
                            # Skip this file and continue with others
                            continue
                        
                    except Exception as e:
                        print(f"Error processing download file {filename}: {str(e)}")
                        continue
                        
            downloads.append(download_data)
    
    return downloads

@app.route('/admin/contact-email', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_contact_email():
    if request.method == 'POST':
        try:
            # Get form data
            service_provider = request.form.get('service_provider')
            email = request.form.get('email')
            password = request.form.get('password')
            auto_reply = request.form.get('auto_reply')
            
            settings = {
                'service_provider': service_provider,
                'email': email,
                'password': password,
                'auto_reply': auto_reply,
                'updated_at': datetime.now().isoformat(),
                'updated_by': current_user.email
            }
            
            # Add SMTP settings if custom provider
            if service_provider == 'custom':
                settings.update({
                    'smtp_host': request.form.get('smtp_host'),
                    'smtp_port': request.form.get('smtp_port'),
                    'use_tls': 'use_tls' in request.form
                })
            
            # Save settings to Firebase
            settings_ref = db.reference('contact_email_settings')
            settings_ref.set(settings)
            
            # Update email service configuration
            email_service.update_settings(settings)
            
            flash('Email settings saved successfully!', 'success')
            return redirect(url_for('admin_contact_email'))
            
        except Exception as e:
            flash(f'Error saving email settings: {str(e)}', 'error')
            return redirect(url_for('admin_contact_email'))
    
    try:
        # Get email settings
        settings_ref = db.reference('contact_email_settings')
        email_settings = settings_ref.get()
        
        # Get page settings
        page_settings_ref = db.reference('contact_page_settings')
        page_settings = page_settings_ref.get()
        
        return render_template('admin/contact_email.html', 
                             settings=email_settings,
                             page_settings=page_settings)
                             
    except Exception as e:
        flash(f'Error loading settings: {str(e)}', 'warning')
        return render_template('admin/contact_email.html',
                             settings=None,
                             page_settings=None)

@app.route('/test-contact-email', methods=['POST'])
@login_required
@admin_required
def test_contact_email():
    try:
        # Get contact email settings
        settings_ref = db.reference('contact_email_settings')
        settings = settings_ref.get()
        
        if not settings or not settings.get('email'):
            return jsonify({
                'success': False,
                'error': 'Email settings not configured'
            }), 400
        
        # Send test email
        subject = 'Test Contact Form Email'
        body = f'''This is a test email to verify contact form settings.
        
Email Configuration:
- Service Provider: {settings['service_provider']}
- Email: {settings['email']}
- SMTP Host: {settings.get('smtp_host', 'N/A')}
- SMTP Port: {settings.get('smtp_port', 'N/A')}
- TLS Enabled: {settings.get('use_tls', 'N/A')}

Auto-reply message: {settings['auto_reply']}

If you received this email, your contact form settings are working correctly.'''
        
        email_service.send_email(
            to=settings['email'],
            subject=subject,
            body=body
        )
        
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@app.route('/admin/contact-page-settings', methods=['POST'])
@login_required
@admin_required
def admin_contact_page_settings():
    try:
        settings = {
            'title': request.form.get('page_title'),
            'description': request.form.get('page_description'),
            'email': request.form.get('contact_email'),
            'phone': request.form.get('contact_phone'),
            'address': request.form.get('contact_address'),
            'updated_at': datetime.now().isoformat(),
            'updated_by': current_user.email
        }
        
        # Save settings to Firebase
        settings_ref = db.reference('contact_page_settings')
        settings_ref.set(settings)
        
        flash('Contact page settings saved successfully!', 'success')
        return redirect(url_for('admin_contact_email'))
        
    except Exception as e:
        flash(f'Error saving contact page settings: {str(e)}', 'error')
        return redirect(url_for('admin_contact_email'))


@app.route('/admin/papers/<paper_id>/download')
@login_required
@admin_required
def download_paper(paper_id):
    try:
        conference_id = (request.args.get('conference_id') or '').strip()

        # Get paper data from Firebase (conference-scoped first if provided)
        paper = None
        if conference_id:
            paper = db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}').get()

        if not paper:
            paper = db.reference(f'papers/{paper_id}').get()

        # Fallback lookup for conference-scoped submissions when conference_id is omitted
        if not paper and not conference_id:
            conferences = get_all_conferences()
            for lookup_conference_id, conference in conferences.items():
                conference_papers = (conference or {}).get('paper_submissions', {}) or {}
                if paper_id in conference_papers:
                    paper = conference_papers.get(paper_id)
                    break
        
        if not paper:
            flash('Paper not found.', 'error')
            return redirect(url_for('admin_submissions'))
            
        file_bytes = None
        file_storage_path = paper.get('file_storage_path')
        if file_storage_path:
            try:
                bucket = storage.bucket()
                blob = bucket.blob(file_storage_path)
                file_bytes = blob.download_as_bytes()
            except Exception as storage_err:
                print(f"Error downloading paper from Firebase Storage: {storage_err}")
                flash('Could not download file from storage.', 'error')
                return redirect(url_for('admin_submissions'))
        else:
            file_data = paper.get('file_data')
            if not file_data:
                flash('Paper file not found.', 'error')
                return redirect(url_for('admin_submissions'))
            try:
                file_bytes = base64.b64decode(file_data)
            except Exception as e:
                print(f"Error decoding base64 file data: {e}")
                flash('Error processing file data.', 'error')
                return redirect(url_for('admin_submissions'))

        file_obj = io.BytesIO(file_bytes)
        
        # Generate a clean filename
        original_filename = paper.get('file_name', 'paper.pdf')
        safe_filename = secure_filename(original_filename)
        
        # Get correct mimetype
        mimetype = paper.get('file_type')
        if not mimetype or mimetype == 'application/octet-stream':
            # Try to guess mimetype from filename
            mimetype, _ = mimetypes.guess_type(original_filename)
            if not mimetype:
                mimetype = 'application/pdf'  # Default to PDF
        
        # Log download attempt
        print(f"Downloading paper {paper_id}: {safe_filename} ({mimetype})")
        
        # Send file with proper headers
        response = send_file(
            file_obj,
            mimetype=mimetype,
            as_attachment=True,
            download_name=safe_filename,
            max_age=0  # Prevent caching
        )
        
        # Add security headers
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        
        return response
        
    except Exception as e:
        print(f"Error downloading paper: {str(e)}")
        flash(f'Error downloading paper: {str(e)}', 'error')
        return redirect(url_for('admin_submissions'))


@app.route('/admin/papers/<paper_id>/download/<int:version>')
@login_required
@admin_required
def download_paper_version(paper_id, version):
    """Download a specific historical version of a paper file."""
    try:
        conference_id = (request.args.get('conference_id') or '').strip()

        # Get paper data from Firebase
        paper = None
        if conference_id:
            paper = db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}').get()

        if not paper:
            paper = db.reference(f'papers/{paper_id}').get()

        # Fallback lookup
        if not paper and not conference_id:
            conferences = get_all_conferences()
            for lookup_conference_id, conference in conferences.items():
                conference_papers = (conference or {}).get('paper_submissions', {}) or {}
                if paper_id in conference_papers:
                    paper = conference_papers.get(paper_id)
                    break

        if not paper:
            flash('Paper not found.', 'error')
            return redirect(url_for('admin_submissions'))

        # Get file_history
        file_history = paper.get('file_history', []) or []
        if isinstance(file_history, dict):
            file_history = list(file_history.values())

        # version 0 = current file, version 1..N = historical versions
        file_bytes = None
        file_storage_path = None
        
        if version == 0:
            # Download current file
            file_storage_path = paper.get('file_storage_path')
            file_data = paper.get('file_data')
            file_name = paper.get('file_name', 'paper.pdf')
            file_type = paper.get('file_type', 'application/pdf')
        else:
            # Download historical version (1-indexed)
            idx = version - 1
            if idx < 0 or idx >= len(file_history):
                flash('File version not found.', 'error')
                return redirect(url_for('admin_submissions'))
            history_entry = file_history[idx]
            file_storage_path = history_entry.get('file_storage_path')
            file_data = history_entry.get('file_data')
            file_name = history_entry.get('file_name', 'paper.pdf')
            file_type = history_entry.get('file_type', 'application/pdf')

        if file_storage_path:
            try:
                bucket = storage.bucket()
                blob = bucket.blob(file_storage_path)
                file_bytes = blob.download_as_bytes()
            except Exception as storage_err:
                print(f"Error downloading paper version from Firebase Storage: {storage_err}")
                flash('Could not download file version from storage.', 'error')
                return redirect(url_for('admin_submissions'))
        else:
            if not file_data:
                flash('Paper file not found for this version.', 'error')
                return redirect(url_for('admin_submissions'))
            try:
                file_bytes = base64.b64decode(file_data)
            except Exception as e:
                print(f"Error decoding file data: {str(e)}")
                flash('Error processing file data.', 'error')
                return redirect(url_for('admin_submissions'))

        file_obj = io.BytesIO(file_bytes)
        safe_filename_str = secure_filename(file_name)

        # Prefix version to filename for clarity
        if version > 0:
            name_root, name_ext = os.path.splitext(safe_filename_str)
            safe_filename_str = f"{name_root}_v{version}{name_ext}"

        mimetype = file_type
        if not mimetype or mimetype == 'application/octet-stream':
            mimetype, _ = mimetypes.guess_type(file_name)
            if not mimetype:
                mimetype = 'application/pdf'

        response = send_file(
            file_obj,
            mimetype=mimetype,
            as_attachment=True,
            download_name=safe_filename_str,
            max_age=0
        )
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        return response

    except Exception as e:
        print(f"Error downloading paper version: {str(e)}")
        flash(f'Error downloading paper: {str(e)}', 'error')
        return redirect(url_for('admin_submissions'))

def send_paper_status_notification(email, paper_title, status, comments):
    """Send email notification for paper status update"""
    subject = f"Paper Submission Status Update - {paper_title}"
    
    # Build the message body using string concatenation
    body = "Dear Author,\n\n"
    body += f"Your paper titled '{paper_title}' has been {status}.\n\n"
    if comments:
        body += "Reviewer Comments:\n"
        body += comments + "\n\n"
    body += "Thanks & regards,\nGlobal Conferences"
    
    try:
        send_email(email, subject, body)
        return True
    except Exception as e:
        print("Error sending paper status notification:", str(e))
        return False

# Default content for home page
default_content = {
    'welcome': {
        'title': 'Welcome to Global Conferences',
        'subtitle': 'Global Institute on Innovative Research',
        'conference_date': 'Global Conferences',
        'message': 'Join us for the premier conference in innovative research'
    },
    'hero': {
        'images': [],
        'conference': {
            'name': 'Global Institute on Innovative Research',
            'date': 'TBA',
            'time': 'TBA',
            'city': 'TBA',
            'highlights': 'Keynote Speakers\nTechnical Sessions\nWorkshops\nNetworking Events'
        }
    },
    'vmo': {
        'vision': 'The Global Institute on Innovative Research (GIIR) is geared towards bringing researchers to share their innovative research findings in the global platform',
        'mission': 'GIIR\'s intention is to initiate, develop and promote research in the fields of Social, Economic, Information Technology, Education and Management Sciences',
        'objectives': 'To provide a world class platform for researchers to share their research findings.\nTo encourage researchers to identify significant research issues.\nTo help in the dissemination of researcher\'s work.'
    },
    'downloads': [],
    'associates': [],
    'footer': {
        'contact_email': '',
        'contact_phone': '',
        'social_media': {
            'facebook': '',
            'twitter': '',
            'linkedin': ''
        },
        'address': '',
        'copyright': '© ' + str(datetime.now().year) + ' Global Institute on Innovative Research. All rights reserved.'
    }
}

@app.context_processor
def inject_year():
    return {'now': datetime.now()}

@app.context_processor
def inject_recaptcha():
    return {'recaptcha_site_key': Config.RECAPTCHA_SITE_KEY or ''}

@app.context_processor
def inject_home_content():
    try:
        # Get home content from Firebase
        content_ref = db.reference('home_content')
        home_content = content_ref.get() or {}
        
        # Ensure all required fields exist with defaults
        if not home_content or 'welcome' not in home_content:
            home_content.setdefault('welcome', {})
        home_content['welcome'].setdefault('title', default_content['welcome']['title'])
        home_content['welcome'].setdefault('subtitle', default_content['welcome']['subtitle'])
        home_content['welcome'].setdefault('conference_date', default_content['welcome']['conference_date'])
        home_content['welcome'].setdefault('message', default_content['welcome']['message'])
        home_content['welcome'].setdefault('subtitle_marquee', False)
        
        if 'hero' not in home_content:
            home_content['hero'] = {}
        if 'images' not in home_content['hero']:
            home_content['hero']['images'] = []
        if 'conference' not in home_content['hero']:
            home_content['hero']['conference'] = {}
        home_content['hero']['conference'].setdefault('name', default_content['hero']['conference']['name'])
        # Migrate: populate 'theme' from old 'name' field if 'theme' not yet saved
        if not home_content['hero']['conference'].get('theme'):
            home_content['hero']['conference']['theme'] = home_content['hero']['conference'].get('name', default_content['hero']['conference']['theme'])
        home_content['hero']['conference'].setdefault('theme', default_content['hero']['conference']['theme'])
        home_content['hero']['conference'].setdefault('date', default_content['hero']['conference']['date'])
        home_content['hero']['conference'].setdefault('time', default_content['hero']['conference']['time'])
        home_content['hero']['conference'].setdefault('city', default_content['hero']['conference']['city'])
        home_content['hero']['conference'].setdefault('highlights', default_content['hero']['conference']['highlights'])
        home_content['hero']['conference'].setdefault('show_countdown', False)
        
        if 'vmo' not in home_content:
            home_content['vmo'] = {}
        home_content['vmo'].setdefault('vision', default_content['vmo']['vision'])
        home_content['vmo'].setdefault('mission', default_content['vmo']['mission'])
        home_content['vmo'].setdefault('objectives', default_content['vmo']['objectives'])
        
        if 'associates' not in home_content:
            home_content['associates'] = []
        if 'downloads' not in home_content:
            home_content['downloads'] = []
        
        if 'footer' not in home_content:
            home_content['footer'] = {}
        home_content['footer'].setdefault('contact_email', '')
        home_content['footer'].setdefault('contact_phone', '')
        home_content['footer'].setdefault('address', '')
        home_content['footer'].setdefault('copyright', default_content['footer']['copyright'])
        if 'social_media' not in home_content['footer']:
            home_content['footer']['social_media'] = {}
        home_content['footer']['social_media'].setdefault('facebook', '')
        home_content['footer']['social_media'].setdefault('twitter', '')
        home_content['footer']['social_media'].setdefault('linkedin', '')
        
        return {'home_content': home_content}
    except Exception as e:
        print(f"Error loading home content: {str(e)}")
        return {'home_content': default_content}

@app.context_processor
def inject_seo_defaults():
    current_path = request.path or '/'
    canonical_url = build_public_url(current_path)
    robots_value = 'noindex, nofollow' if is_noindex_path(current_path) else 'index, follow'

    return {
        'seo': {
            'default_title': DEFAULT_SEO_TITLE,
            'default_description': DEFAULT_SEO_DESCRIPTION,
            'site_name': DEFAULT_SEO_TITLE,
            'canonical_url': canonical_url,
            'base_url': get_public_base_url(),
            'og_image_url': build_public_url(url_for('static', filename='images/logotrans.png')),
            'robots': robots_value,
            'keywords': 'GIIR, international conference, research conference, paper submission, academic conference',
        }
    }

@app.route('/admin/call-for-papers-content', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_call_for_papers_content():
    try:
        if request.method == 'POST':
            # Process page header
            page_header = {
                'title': request.form.get('page_title', 'Call for Papers'),
                'subtitle': request.form.get('page_subtitle', 'Submit your research to be part of Global Conferences')
            }
            
            # Process topics of interest
            topics = []
            topic_titles = request.form.getlist('topic_titles[]')
            
            print(f"DEBUG - Admin CFP POST - Number of topics: {len(topic_titles)}")
            print(f"DEBUG - Admin CFP POST - Topic titles: {topic_titles}")
            
            for i, title in enumerate(topic_titles):
                subtopics = request.form.getlist(f'topic_subtopics[{i}][]')
                print(f"DEBUG - Admin CFP POST - Topic {i}: {title} with {len(subtopics)} subtopics")
                topics.append({
                    'title': title,
                    'subtopics': subtopics
                })
            
            # Process important dates
            important_dates = []
            date_icons = request.form.getlist('date_icons[]')
            date_titles = request.form.getlist('date_titles[]')
            date_values = request.form.getlist('date_values[]')
            date_times = request.form.getlist('date_times[]')
            
            for i in range(len(date_titles)):
                important_dates.append({
                    'icon': date_icons[i] if i < len(date_icons) else '',
                    'title': date_titles[i],
                    'date': date_values[i],
                    'time': date_times[i] if i < len(date_times) else ''
                })
            
            # Process submission guidelines
            submission_guidelines = []
            guideline_titles = request.form.getlist('guideline_titles[]')
            
            for i, title in enumerate(guideline_titles):
                items = request.form.getlist(f'guideline_items[{i}][]')
                # Store items as a proper list field, not using the dict.items method
                submission_guidelines.append({
                    'title': title,
                    'guideline_items': items  # Use guideline_items instead of items for storage
                })
            
            # Process CTA section
            cta = {
                'submit_button_text': request.form.get('submit_button_text', 'Submit Your Paper'),
                'template_button_text': request.form.get('template_button_text', 'Download Template'),
                'template_url': request.form.get('template_url', '#')
            }
            
            # Process Plagiarism Policy section
            plagiarism_policy = {
                'enabled': request.form.get('plagiarism_policy_enabled') == 'on',
                'title': request.form.get('plagiarism_policy_title', 'Plagiarism Policy & Publication Ethics'),
                'content': request.form.get('plagiarism_policy_content', ''),
                'turnitin_url': request.form.get('turnitin_url', 'https://www.turnitin.com/')
            }
            
            # Compile the final data structure
            cfp_content = {
                'page_header': page_header,
                'topics_intro': request.form.get('topics_intro', 'We invite high-quality original research papers in the following areas (but not limited to):'),
                'topics': topics,
                'important_dates': important_dates,
                'submission_guidelines': submission_guidelines,
                'plagiarism_policy': plagiarism_policy,
                'cta': cta
            }
            
            # Print the final structure before saving
            print(f"DEBUG - Admin CFP POST - Final topics structure: {cfp_content['topics']}")
            
            # Save to Firebase
            db.reference('call_for_papers_content').set(cfp_content)
            flash('Call for Papers content updated successfully!', 'success')
            return redirect(url_for('admin_call_for_papers_content'))
        
        # GET request - load current content
        cfp_content = db.reference('call_for_papers_content').get() or {}
        
        # Set up default values if they don't exist in the fetched data
        if 'page_header' not in cfp_content:
            cfp_content['page_header'] = {
                'title': 'Call for Papers',
                'subtitle': 'Submit your research to be part of Global Conferences'
            }
            
        if 'cta' not in cfp_content:
            cfp_content['cta'] = {
                'submit_button_text': 'Submit Your Paper',
                'template_button_text': 'Download Template',
                'template_url': '#'
            }
            
        # Ensure other required sections exist
        if 'topics_intro' not in cfp_content:
            cfp_content['topics_intro'] = 'We invite high-quality original research papers in the following areas (but not limited to):'
            
        if 'topics' not in cfp_content:
            cfp_content['topics'] = []
            
        if 'important_dates' not in cfp_content:
            cfp_content['important_dates'] = []
            
        if 'submission_guidelines' not in cfp_content:
            cfp_content['submission_guidelines'] = []
        
        # Fix existing submission guidelines structure
        for guideline in cfp_content['submission_guidelines']:
            # If guideline doesn't have guideline_items field, but has title, convert it
            if 'guideline_items' not in guideline and 'title' in guideline:
                # Move the title content to guideline_items as a single item
                title_content = guideline['title']
                guideline['guideline_items'] = [title_content] if title_content else []
                guideline['title'] = 'Research Guidelines'  # Set a default category title
            
        # Ensure plagiarism policy section exists
        if 'plagiarism_policy' not in cfp_content:
            cfp_content['plagiarism_policy'] = {
                'enabled': True,
                'title': 'Plagiarism Policy & Publication Ethics',
                'content': 'The 9th International Academic Conference on Education follows strict anti-plagiarism policies and, as such, checks every submission for plagiarism using Turnitin. All articles submitted to the conference first undergo a plagiarism check before being sent to our scientific committee for review. The submission will be automatically rejected at any time if found plagiarized. If you\'d like to find out more information about the Turnitin software, click on the following link:',
                'turnitin_url': 'https://www.turnitin.com/'
            }
        
        print(f"DEBUG - Admin CFP GET - Final CFP content: {cfp_content}")
        return render_template('admin/call_for_papers_content.html', cfp_content=cfp_content)
    
    except Exception as e:
        flash(f'Error: {str(e)}', 'danger')
        print(f"Error in admin_call_for_papers_content: {str(e)}")
        # Provide complete default structure when error occurs
        default_cfp_content = {
            'page_header': {
                'title': 'Call for Papers',
                'subtitle': 'Submit your research to be part of Global Conferences'
            },
            'topics_intro': 'We invite high-quality original research papers in the following areas (but not limited to):',
            'topics': [],
            'important_dates': [],
            'submission_guidelines': [],
            'plagiarism_policy': {
                'enabled': True,
                'title': 'Plagiarism Policy & Publication Ethics',
                'content': 'The 9th International Academic Conference on Education follows strict anti-plagiarism policies and, as such, checks every submission for plagiarism using Turnitin. All articles submitted to the conference first undergo a plagiarism check before being sent to our scientific committee for review. The submission will be automatically rejected at any time if found plagiarized. If you\'d like to find out more information about the Turnitin software, click on the following link:',
                'turnitin_url': 'https://www.turnitin.com/'
            },
            'cta': {
                'submit_button_text': 'Submit Your Paper',
                'template_button_text': 'Download Template',
                'template_url': '#'
            }
        }
        return render_template('admin/call_for_papers_content.html', cfp_content=default_cfp_content)

@app.route('/admin/speakers', methods=['GET'])
@login_required
@admin_required
def admin_speakers():
    try:
        # Get all speakers from Firebase
        speakers_ref = db.reference('speakers')
        speakers = speakers_ref.get() or {}
        
        # Sort speakers by name
        sorted_speakers = dict(sorted(
            speakers.items(),
            key=lambda x: x[1].get('name', '').lower()
        ))
        
        return render_template(
            'admin/speakers.html',
            speakers=sorted_speakers,
            site_design=get_site_design()
        )
    except Exception as e:
        flash(f'Error loading speakers: {str(e)}', 'error')
        return render_template(
            'admin/speakers.html',
            speakers={},
            site_design=get_site_design()
        )

@app.route('/admin/speakers/new', methods=['GET', 'POST'], endpoint='add_speaker')
@login_required
@admin_required
def add_speaker():
    if request.method == 'POST':
        try:
            # Get form data
            speaker_data = {
                'name': request.form.get('name', '').strip(),
                'title': request.form.get('title', '').strip(),
                'organization': request.form.get('organization', '').strip(),
                'bio': request.form.get('bio', '').strip(),
                'status': request.form.get('status', 'current'),  # Default to 'current' if not provided
                'created_at': datetime.now().isoformat(),
                'updated_at': datetime.now().isoformat()
            }
            
            # Validate required fields
            required_fields = ['name', 'title', 'organization']
            for field in required_fields:
                if not speaker_data.get(field):
                    flash(f'Field "{field}" is required.', 'error')
                    return redirect(url_for('add_speaker'))
            
            # Handle profile image upload
            if 'profile_image' in request.files:
                file = request.files['profile_image']
                if file and file.filename and allowed_image_file(file.filename):
                    try:
                        # Generate unique filename
                        original_filename = secure_filename(file.filename)
                        ext = os.path.splitext(original_filename)[1].lower()
                        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                        unique_id = str(uuid.uuid4())[:8]
                        unique_filename = f"{timestamp}_{unique_id}{ext}"
                        
                        # Upload to Firebase Storage and get public URL
                        public_url = upload_speaker_image_to_firebase(file, unique_filename)
                        
                        # Add image URL to speaker data
                        speaker_data['profile_image'] = public_url
                    except Exception as e:
                        print(f"Error uploading profile image: {str(e)}")
                        flash(f'Error uploading profile image: {str(e)}', 'error')
                        return redirect(url_for('add_speaker'))
            
            # Save speaker to Firebase
            speakers_ref = db.reference('speakers')
            speakers_ref.push(speaker_data)
            
            flash('Speaker added successfully!', 'success')
            return redirect(url_for('admin_speakers'))
            
        except Exception as e:
            flash(f'Error adding speaker: {str(e)}', 'error')
            return redirect(url_for('add_speaker'))
    
    # GET request - render form
    return render_template(
        'admin/speaker_form.html',
        speaker=None,
        action="Add",
        site_design=get_site_design()
    )

@app.route('/admin/speakers/<speaker_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_speaker(speaker_id):
    # Get speaker data
    speaker_ref = db.reference(f'speakers/{speaker_id}')
    speaker = speaker_ref.get()
    
    if not speaker:
        flash('Speaker not found.', 'error')
        return redirect(url_for('admin_speakers'))
    
    if request.method == 'POST':
        try:
            # Get form data
            speaker_data = {
                'name': request.form.get('name', '').strip(),
                'title': request.form.get('title', '').strip(),
                'organization': request.form.get('organization', '').strip(),
                'bio': request.form.get('bio', '').strip(),
                'status': request.form.get('status', 'current'),  # Default to 'current' if not provided
                'updated_at': datetime.now().isoformat()
            }
            
            # Validate required fields
            required_fields = ['name', 'title', 'organization']
            for field in required_fields:
                if not speaker_data.get(field):
                    flash(f'Field "{field}" is required.', 'error')
                    return redirect(url_for('edit_speaker', speaker_id=speaker_id))
            
            # Handle profile image upload
            if 'profile_image' in request.files:
                file = request.files['profile_image']
                if file and file.filename and allowed_image_file(file.filename):
                    try:
                        # Delete old image from Firebase Storage if exists
                        if speaker.get('profile_image'):
                            try:
                                old_image_url = speaker['profile_image']
                                if 'firebasestorage.app' in old_image_url or 'storage.googleapis.com' in old_image_url:
                                    bucket = get_firebase_storage_bucket()
                                    
                                    old_filename = None
                                    if 'speakers%2F' in old_image_url:
                                        old_filename = old_image_url.split('speakers%2F')[1].split('?')[0]
                                    elif '/speakers/' in old_image_url:
                                        old_filename = old_image_url.split('/speakers/')[1].split('?')[0]

                                    if old_filename:
                                        old_blob = bucket.blob(f'speakers/{old_filename}')
                                        if old_blob.exists():
                                            old_blob.delete()
                                            print(f"Successfully deleted old speaker image from Firebase: {old_filename}")
                            except Exception as e:
                                print(f"Error deleting old speaker image: {str(e)}")
                        
                        # Generate unique filename
                        original_filename = secure_filename(file.filename)
                        ext = os.path.splitext(original_filename)[1].lower()
                        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                        unique_id = str(uuid.uuid4())[:8]
                        unique_filename = f"{timestamp}_{unique_id}{ext}"
                        
                        # Upload to Firebase Storage and get public URL
                        public_url = upload_speaker_image_to_firebase(file, unique_filename)
                        
                        # Add image URL to speaker data
                        speaker_data['profile_image'] = public_url
                    except Exception as e:
                        print(f"Error uploading profile image: {str(e)}")
                        flash(f'Error uploading profile image: {str(e)}', 'error')
                        return redirect(url_for('edit_speaker', speaker_id=speaker_id))
            else:
                # Keep existing profile image
                speaker_data['profile_image'] = speaker.get('profile_image', '')
            
            # Update speaker in Firebase
            speaker_ref.update(speaker_data)
            
            flash('Speaker updated successfully!', 'success')
            return redirect(url_for('admin_speakers'))
            
        except Exception as e:
            flash(f'Error updating speaker: {str(e)}', 'error')
            return redirect(url_for('edit_speaker', speaker_id=speaker_id))
    
    # GET request - render form with speaker data
    return render_template(
        'admin/speaker_form.html',
        speaker=speaker,
        speaker_id=speaker_id,
        action="Edit",
        site_design=get_site_design()
    )

@app.route('/admin/speakers/<speaker_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_speaker(speaker_id):
    try:
        # Get speaker data
        speaker_ref = db.reference(f'speakers/{speaker_id}')
        speaker = speaker_ref.get()
        
        if not speaker:
            return jsonify({'success': False, 'error': 'Speaker not found'}), 404
        
        # Delete profile image if exists
        if speaker.get('profile_image'):
            try:
                image_url = speaker['profile_image']
                if 'firebasestorage.app' in image_url or 'storage.googleapis.com' in image_url:
                    bucket = get_firebase_storage_bucket()
                    
                    old_filename = None
                    if 'speakers%2F' in image_url:
                        old_filename = image_url.split('speakers%2F')[1].split('?')[0]
                    elif '/speakers/' in image_url:
                        old_filename = image_url.split('/speakers/')[1].split('?')[0]

                    if old_filename:
                        old_blob = bucket.blob(f'speakers/{old_filename}')
                        if old_blob.exists():
                            old_blob.delete()
                            print(f"Successfully deleted speaker image from Firebase: {old_filename}")
                elif '/static/uploads/speakers/' in image_url:
                    # Handle legacy local files
                    filename = image_url.split('/static/uploads/speakers/')[1]
                    file_path = os.path.join(app.static_folder, 'uploads', 'speakers', filename)
                    
                    # Delete file if exists
                    if os.path.exists(file_path):
                        os.remove(file_path)
                        print(f"Successfully deleted legacy speaker image: {file_path}")
            except Exception as e:
                print(f"Error deleting speaker image: {str(e)}")
        
        # Delete speaker from Firebase
        speaker_ref.delete()
        
        return jsonify({'success': True})
    except Exception as e:
        print(f"Error deleting speaker: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500

# Add this context processor after existing ones
@app.context_processor
def inject_has_speakers():
    try:
        # Check if there are any speakers in Firebase
        speakers_ref = db.reference('speakers')
        speakers_data = speakers_ref.get() or {}
        has_speakers = len(speakers_data) > 0
        
        # Count current and past speakers
        current_speakers_count = sum(1 for s in speakers_data.values() if s.get('status') != 'past')
        past_speakers_count = sum(1 for s in speakers_data.values() if s.get('status') == 'past')
        
        return {
            'has_speakers': has_speakers,
            'has_current_speakers': current_speakers_count > 0,
            'has_past_speakers': past_speakers_count > 0
        }
    except Exception as e:
        print(f"Error checking speakers: {str(e)}")
        return {
            'has_speakers': False,
            'has_current_speakers': False,
            'has_past_speakers': False
        }

@app.context_processor
def inject_publications_visibility():
    """Expose publications page visibility flag to every template."""
    try:
        visible = db.reference('publications_settings/visible').get()
        # Default to True when the key hasn't been set yet
        return dict(publications_page_visible=visible if visible is not None else True)
    except Exception:
        return dict(publications_page_visible=True)

@app.context_processor
def inject_admin_menu():
    admin_menu = [
        {'text': 'Dashboard', 'url': 'admin_dashboard', 'icon': 'tachometer-alt'},
        {'text': 'Conferences', 'url': 'admin_conferences', 'icon': 'calendar'},
        {'text': 'Home Content', 'url': 'admin_home_content', 'icon': 'home'},
        {'text': 'About Content', 'url': 'admin_about_content', 'icon': 'info-circle'},
        {'text': 'Author Guidelines', 'url': 'admin_author_guidelines', 'icon': 'book'},
        {'text': 'Call for Papers', 'url': 'admin_call_for_papers_content', 'icon': 'file-alt'},
        {'text': 'Paper Submission Settings', 'url': 'admin_paper_submission_settings', 'icon': 'file-upload'},
        {'text': 'Submission Notifications', 'url': 'admin_submission_notification_emails', 'icon': 'bell'},
        {'text': 'Design Settings', 'url': 'admin_design', 'icon': 'palette'},
        {'text': 'Venue', 'url': 'admin_venue', 'icon': 'map-marker-alt'},
        {'text': 'Speakers', 'url': 'admin_speakers', 'icon': 'microphone'},
        {'text': 'Programme', 'url': 'admin_schedule', 'icon': 'calendar-alt'},
        {'text': 'Registration Fees', 'url': 'admin_registration_fees', 'icon': 'dollar-sign'},
        {'text': 'User Management', 'url': 'admin_users', 'icon': 'users'},
        {'text': 'Registrations', 'url': 'admin_registrations', 'icon': 'user-plus'},
        {'text': 'Guest Speaker Applications', 'url': 'admin_guest_speaker_applications', 'icon': 'id-badge'},
        {'text': 'Submissions', 'url': 'admin_submissions', 'icon': 'paper-plane'},
        {'text': 'Announcements', 'url': 'admin_announcements', 'icon': 'bullhorn'},
        {'text': 'Email Templates', 'url': 'admin_email_templates', 'icon': 'envelope-open-text'},
        {'text': 'Downloads', 'url': 'admin_downloads', 'icon': 'download'},
        {'text': 'Conference Proceedings', 'url': 'admin_conference_proceedings', 'icon': 'book-open'},
        {'text': 'Conference Galleries', 'url': 'admin_conference_galleries', 'icon': 'images'},
        {'text': 'Publications', 'url': 'admin_publications', 'icon': 'book-reader'},
    ]
    return dict(admin_menu=admin_menu)

@app.route('/conference-proceedings')
def conference_proceedings():
    """Display conference proceedings/publications"""
    try:
        # Get content from Firebase
        content_ref = db.reference('conference_proceedings_content')
        content = content_ref.get() or {}
        
        # Get downloads from Firebase and filter for manuscript templates
        downloads_ref = db.reference('downloads')
        all_downloads = downloads_ref.get() or {}
        
        # Filter downloads for manuscript templates and conference proceedings
        downloads = {}
        if all_downloads:
            for key, item in all_downloads.items():
                category = item.get('category', '').lower()
                
                # Include manuscript templates and conference proceedings
                if category in ['manuscript_templates', 'conference_proceedings', 'latex_templates']:
                    # Determine display category based on file type or category
                    file_type = item.get('type', '').lower()
                    
                    if file_type in ['tex', 'latex'] or 'latex' in category:
                        display_category = 'LaTeX'
                    elif file_type in ['doc', 'docx'] or 'word' in category:
                        display_category = 'Microsoft Word'
                    elif 'overleaf' in item.get('description', '').lower():
                        display_category = 'Overleaf'
                    else:
                        display_category = 'General'
                    
                    if display_category not in downloads:
                        downloads[display_category] = []
                    
                    # Create download item with proper structure
                    download_item = {
                        'id': key,
                        'title': item.get('title', 'Untitled'),
                        'description': item.get('description', 'Conference template for manuscript preparation'),
                        'file_type': file_type,
                        'format': display_category,
                        'size': item.get('file_size', ''),
                        'url': item.get('file_url', item.get('external_url', '#')),
                        'external_url': item.get('external_url', ''),
                        'updated_at': item.get('updated_at', '')
                    }
                    downloads[display_category].append(download_item)
        
        # Define category information for the template
        category_info = {
            'LaTeX': {
                'title': 'LaTeX Templates',
                'description': 'Professional LaTeX templates for academic paper formatting',
                'icon': 'fas fa-file-code'
            },
            'Microsoft Word': {
                'title': 'Microsoft Word Templates',
                'description': 'Easy-to-use Word templates for manuscript preparation',
                'icon': 'fas fa-file-word'
            },
            'Overleaf': {
                'title': 'Overleaf Templates',
                'description': 'Online collaborative LaTeX editing templates',
                'icon': 'fas fa-share-alt'
            },
            'General': {
                'title': 'General Templates',
                'description': 'Various template formats for conference submissions',
                'icon': 'fas fa-file'
            }
        }
        
        # Get site design
        site_design = get_site_design()
        
        return render_template('user/conference_proceedings.html',
                             downloads=downloads,
                             category_info=category_info,
                             content=content,
                             site_design=site_design)
    except Exception as e:
        print(f"Error loading conference proceedings: {e}")
        flash('Error loading conference proceedings.', 'error')
        return redirect(url_for('home'))


@app.route('/download-template/<download_id>')
def download_template(download_id):
    """Proxy route that forces a file download for conference manuscript templates.
    This is needed because the HTML `download` attribute does not work for
    cross-origin URLs (e.g. external storage links).
    """
    try:
        # Look up the download record in Firebase
        download_ref = db.reference(f'downloads/{download_id}')
        item = download_ref.get()

        if not item:
            flash('Download not found.', 'error')
            return redirect(url_for('conference_proceedings'))

        file_url = item.get('file_url', '')
        external_url = item.get('external_url', '')
        firebase_url = item.get('firebase_url', '')
        title = item.get('title', 'template')
        file_type = item.get('file_type', '')
        original_filename = f"{secure_filename(title)}.{file_type}" if file_type else secure_filename(title)

        import urllib.request
        import mimetypes
        mime_type, _ = mimetypes.guess_type(original_filename)
        mime_type = mime_type or 'application/octet-stream'

        # 1. Firebase Storage public URL — most reliable
        if firebase_url and firebase_url.startswith('http'):
            try:
                req = urllib.request.Request(firebase_url, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    file_data = resp.read()
                response = make_response(file_data)
                response.headers['Content-Type'] = mime_type
                response.headers['Content-Disposition'] = f'attachment; filename="{original_filename}"'
                return response
            except Exception as proxy_err:
                print(f"Firebase proxy error for {download_id}: {proxy_err}")

        # 2. Local static file — serve directly
        if file_url and file_url.startswith('/static/'):
            relative_path = file_url.lstrip('/')
            abs_path = os.path.join(app.root_path, relative_path.replace('/', os.sep))
            if os.path.exists(abs_path):
                directory = os.path.dirname(abs_path)
                fname = os.path.basename(abs_path)
                return send_from_directory(
                    directory,
                    fname,
                    as_attachment=True,
                    download_name=original_filename
                )

        # 3. External URL (e.g. old Firebase Storage link stored in file_url or external_url)
        for candidate in [file_url, external_url]:
            if candidate and candidate.startswith('http'):
                try:
                    req = urllib.request.Request(candidate, headers={'User-Agent': 'Mozilla/5.0'})
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        file_data = resp.read()
                    response = make_response(file_data)
                    response.headers['Content-Type'] = mime_type
                    response.headers['Content-Disposition'] = f'attachment; filename="{original_filename}"'
                    return response
                except Exception as proxy_err:
                    print(f"Proxy download error for {download_id} ({candidate}): {proxy_err}")

        # 4. Last resort: try Firebase Storage using the filename from file_url
        #    Handles old records where local file is gone but file was uploaded to
        #    Firebase Storage under downloads/<filename>
        if file_url and file_url.startswith('/static/'):
            stored_filename = os.path.basename(file_url)
            try:
                bucket = storage.bucket()
                blob = bucket.blob(f"downloads/{stored_filename}")
                if blob.exists():
                    blob.make_public()
                    fb_url = blob.public_url
                    # Cache the URL back into Firebase DB for next time
                    download_ref = db.reference(f'downloads/{download_id}')
                    download_ref.update({'firebase_url': fb_url})
                    print(f"Auto-recovered firebase_url for {download_id}: {fb_url}")
                    req = urllib.request.Request(fb_url, headers={'User-Agent': 'Mozilla/5.0'})
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        file_data = resp.read()
                    response = make_response(file_data)
                    response.headers['Content-Type'] = mime_type
                    response.headers['Content-Disposition'] = f'attachment; filename="{original_filename}"'
                    return response
            except Exception as fb_err:
                print(f"Firebase Storage fallback failed for {download_id}: {fb_err}")

        flash('No file available for download.', 'warning')
        return redirect(url_for('conference_proceedings'))

    except Exception as e:
        print(f"Error in download_template route: {e}")
        flash('Error downloading file. Please try again.', 'error')
        return redirect(url_for('conference_proceedings'))


# =============================================================================
# MULTI-CONFERENCE SUPPORT ROUTES
# =============================================================================

DEFAULT_CONFERENCE_PROGRAMME = """Tentative GIIR Conference Programme

The Definite GIIR Programme Schedule will be emailed to all delegates after the last date of registration.

9:00 AM - 9:30 AM

Registration at Desk

9:30 AM - 10:00 AM

Inaugural Session Keynote / Guest Speech by Speaker(s)

10:00 AM- 10:15 AM

Breakfast & Tea Break

10:15 AM - 1:00 PM

Technical Session-1

1:00 PM - 2:00 PM

Lunch

2:00 PM - 4:00 PM

Technical Session-2

4:00 PM - 4:30 PM

Certificate Distribution & Award Ceremony

4:30 PM - 4:45 PM

Closing Ceremony"""


def resolve_conference_programme(conference):
    """Return custom programme text from Firebase, or the global default."""
    if not conference:
        return DEFAULT_CONFERENCE_PROGRAMME
    raw = conference.get('programme')
    if raw is None:
        return DEFAULT_CONFERENCE_PROGRAMME
    text = str(raw).strip()
    return text if text else DEFAULT_CONFERENCE_PROGRAMME


def resolve_conference_important_dates(conference):
    """
    Returns a dictionary of important paper submission dates for a conference:
    - paper_submission_deadline
    - camera_ready_deadline
    - registration_deadline
    Uses configured values from conference RTDB object, falling back to sensible relative dates
    based on start_date or registration fees.
    """
    if not conference:
        conference = {}

    basic_info = conference.get('basic_info', {})
    important_dates = conference.get('important_dates') or basic_info.get('important_dates') or {}
    fees = conference.get('fees', {})

    start_date_str = basic_info.get('start_date', '')
    start_date_obj = None
    if start_date_str:
        try:
            start_date_obj = datetime.strptime(start_date_str.strip(), '%Y-%m-%d').date()
        except ValueError:
            pass

    # Paper Submission Deadline
    sub_deadline = (
        important_dates.get('paper_submission_deadline')
        or basic_info.get('paper_submission_deadline')
        or ''
    ).strip()
    if not sub_deadline and start_date_obj:
        sub_deadline = (start_date_obj - timedelta(days=45)).strftime('%Y-%m-%d')

    # Camera-Ready Deadline
    cam_deadline = (
        important_dates.get('camera_ready_deadline')
        or basic_info.get('camera_ready_deadline')
        or ''
    ).strip()
    if not cam_deadline and start_date_obj:
        cam_deadline = (start_date_obj - timedelta(days=30)).strftime('%Y-%m-%d')

    # Registration Deadline
    reg_deadline = (
        important_dates.get('registration_deadline')
        or basic_info.get('registration_deadline')
        or (fees.get('early_bird', {}).get('deadline') if isinstance(fees, dict) else '')
        or ''
    ).strip()
    if not reg_deadline and start_date_obj:
        reg_deadline = (start_date_obj - timedelta(days=15)).strftime('%Y-%m-%d')

    return {
        'paper_submission_deadline': sub_deadline,
        'camera_ready_deadline': cam_deadline,
        'registration_deadline': reg_deadline
    }


def get_conference_data(conference_id):
    """Get conference data from Firebase"""
    try:
        conference_ref = db.reference(f'conferences/{conference_id}')
        conference = conference_ref.get()
        return conference
    except Exception as e:
        print(f"Error getting conference data: {e}")
        return None

def _get_about_content_conference(conference_id: str):
    """Resolve a conference-like object from Admin About Content future_conferences when using synthetic IDs.

    Synthetic ID pattern: about_future_{year}_{idx}
    """
    try:
        if not conference_id or not conference_id.startswith('about_future_'):
            return None

        # Timezone setup
        sast_tz = pytz.timezone('Africa/Johannesburg')

        # Local helpers (match discover route)
        def _parse_date(value):
            try:
                if not value:
                    return None
                text = str(value)
                dt = None
                try:
                    dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
                except Exception:
                    dt = datetime.strptime(text, '%Y-%m-%d')
                if getattr(dt, 'tzinfo', None) is None:
                    dt = sast_tz.localize(dt)
                else:
                    dt = dt.astimezone(sast_tz)
                return dt
            except Exception:
                return None

        month_map = {
            'jan': 1, 'january': 1,
            'feb': 2, 'february': 2,
            'mar': 3, 'march': 3,
            'apr': 4, 'april': 4,
            'may': 5,
            'jun': 6, 'june': 6,
            'jul': 7, 'july': 7,
            'aug': 8, 'august': 8,
            'sep': 9, 'sept': 9, 'september': 9,
            'oct': 10, 'october': 10,
            'nov': 11, 'november': 11,
            'dec': 12, 'december': 12,
        }

        def _build_date(y_str, d_entry):
            try:
                day_raw = d_entry.get('date')
                month_raw = d_entry.get('month')
                day = str(day_raw).strip() if day_raw is not None else ''
                month_txt = str(month_raw).strip().lower() if month_raw is not None else ''
                month_num = None
                if month_txt.isdigit():
                    try:
                        month_num = int(month_txt)
                    except Exception:
                        month_num = None
                if month_num is None:
                    month_num = month_map.get(month_txt)
                if not (y_str and day and month_num):
                    return None
                iso_str = f"{int(y_str):04d}-{int(month_num):02d}-{int(day):02d}"
                return _parse_date(iso_str)
            except Exception:
                return None

        about_content = db.reference('about_content').get() or {}
        future_section = (about_content.get('future_conferences') or {})
        if not (future_section.get('section_enabled') and isinstance(future_section.get('conferences'), list)):
            return None

        # Extract index from id
        # Expected pattern: about_future_{year}_{idx}
        try:
            parts = conference_id.split('_')
            idx = int(parts[-1])
        except Exception:
            idx = None

        # Iterate and match by index order
        current_idx = -1
        for conf in future_section['conferences']:
            if not conf or not conf.get('enabled'):
                continue
            current_idx += 1
            if idx is not None and current_idx != idx:
                continue

            year = str(conf.get('year') or '').strip()
            title = (conf.get('title') or '').strip()
            dates = conf.get('dates') or []
            if not (title and year and dates):
                continue

            start_dt = _build_date(year, dates[0]) if dates else None
            end_dt = _build_date(year, dates[-1]) if dates else start_dt
            if not start_dt:
                continue

            now_sast = datetime.now(sast_tz)
            if start_dt and now_sast < start_dt:
                status_val = 'upcoming'
            elif end_dt and now_sast > end_dt:
                status_val = 'past'
            else:
                status_val = 'active'

            platform = (conf.get('platform') or '').strip()
            desc_bits = []
            if platform:
                desc_bits.append(f"Platform: {platform}")
            if dates:
                human_dates = ", ".join([
                    f"{d.get('date')}/{d.get('month')}" for d in dates if d
                ])
                if human_dates:
                    desc_bits.append(f"Dates: {human_dates}")
            description = " | ".join(desc_bits)

            return {
                'basic_info': {
                    'name': title,
                    'year': year,
                    'description': description,
                    'start_date': start_dt.isoformat() if start_dt else '',
                    'end_date': end_dt.isoformat() if end_dt else '',
                    'location': '',
                    'timezone': 'Africa/Johannesburg',
                    'website': '',
                    'status': status_val
                },
                'settings': {
                    'registration_enabled': False if status_val == 'past' else False,
                    'paper_submission_enabled': False,
                    'review_enabled': False
                }
            }

        return None
    except Exception as e:
        print(f"Error resolving about_content conference: {e}")
        return None

@app.route('/admin/conference-galleries')
@login_required
@admin_required
def admin_conference_galleries():
    """Admin interface for managing conference galleries"""
    try:
        # Get all conferences
        conferences = get_all_conferences()

        return render_template('admin/conference_galleries.html',
                             conferences=conferences,
                             site_design=get_site_design(),
                             tinymce_api_key=app.config.get('TINYMCE_API_KEY'))

    except Exception as e:
        print(f"Error loading conference galleries: {e}")
        flash(f'Error loading conference galleries: {str(e)}', 'danger')
        return render_template('admin/conference_galleries.html',
                             conferences={},
                             site_design=get_site_design(),
                             tinymce_api_key=app.config.get('TINYMCE_API_KEY'))

@app.route('/admin/conference-galleries/<conference_id>/upload', methods=['POST'])
@login_required
@admin_required
def upload_gallery_image(conference_id):
    """Upload an image to a conference gallery"""
    try:
        if 'image' not in request.files:
            return jsonify({'success': False, 'error': 'No image file provided'}), 400

        file = request.files['image']
        if file.filename == '':
            return jsonify({'success': False, 'error': 'No file selected'}), 400

        if file and allowed_image_file(file.filename):
            # Generate unique filename
            filename = secure_filename(f"{conference_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{file.filename}")
            file_path = f"gallery/{conference_id}/{filename}"

            # Get file size before upload
            file_size = len(file.read())
            file.seek(0)  # Reset file pointer after reading size

            # Upload to Firebase Storage
            print(f"Uploading to Firebase Storage: {file_path}")
            bucket = storage.bucket()
            blob = bucket.blob(file_path)

            try:
                blob.upload_from_file(file, content_type=file.content_type)
                blob.make_public()
                print(f"✅ Successfully uploaded to Firebase Storage")
            except Exception as e:
                print(f"❌ Firebase Storage upload failed: {str(e)}")
                return jsonify({'success': False, 'error': f'Storage upload failed: {str(e)}'}), 500

            # Get public URL
            image_url = blob.public_url
            print(f"📎 Public URL: {image_url}")

            # Save image metadata to database
            image_data = {
                'filename': filename,
                'original_name': file.filename,
                'url': image_url,
                'uploaded_by': current_user.email,
                'uploaded_at': datetime.now().isoformat(),
                'conference_id': conference_id,
                'file_size': file_size,
                'content_type': file.content_type
            }

            gallery_ref = db.reference(f'conferences/{conference_id}/gallery')
            new_image_ref = gallery_ref.push(image_data)

            return jsonify({
                'success': True,
                'message': 'Image uploaded successfully',
                'image_id': new_image_ref.key,
                'image_url': image_url
            })

        return jsonify({'success': False, 'error': 'Invalid file type'}), 400

    except Exception as e:
        print(f"Error uploading gallery image: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/images')
@login_required
@admin_required
def get_gallery_images(conference_id):
    """Get all images for a conference gallery"""
    try:
        gallery_ref = db.reference(f'conferences/{conference_id}/gallery')
        images = gallery_ref.get() or {}

        # Convert to list and sort by upload date
        images_list = []
        for image_id, image_data in images.items():
            image_data['image_id'] = image_id
            images_list.append(image_data)

        images_list.sort(key=lambda x: x.get('uploaded_at', ''), reverse=True)

        return jsonify(images_list)

    except Exception as e:
        print(f"Error getting gallery images: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/images/<image_id>', methods=['DELETE'])
@login_required
@admin_required
def delete_gallery_image(conference_id, image_id):
    """Delete an image from a conference gallery"""
    try:
        # Get image data first
        image_ref = db.reference(f'conferences/{conference_id}/gallery/{image_id}')
        image_data = image_ref.get()

        if not image_data:
            return jsonify({'success': False, 'error': 'Image not found'}), 404

        # Only delete from Firebase Storage if no featured attendee still references this URL
        image_url = image_data.get('url')
        referenced_by_attendee = False
        if image_url:
            attendees_data = db.reference(f'conferences/{conference_id}/gallery_attendees').get() or {}
            for att in attendees_data.values():
                if isinstance(att, dict) and att.get('photo_url') == image_url:
                    referenced_by_attendee = True
                    break

        if not referenced_by_attendee:
            try:
                bucket = storage.bucket()
                blob = bucket.blob(f"gallery/{conference_id}/{image_data['filename']}")
                blob.delete()
            except Exception as e:
                print(f"Error deleting from storage: {e}")
                # Continue anyway to clean up database

        # Delete from database
        image_ref.delete()

        # If this image was set as the gallery card cover, clear it so the card doesn't break
        cover_ref = db.reference(f'conferences/{conference_id}/gallery_cover')
        cover_data = cover_ref.get()
        if isinstance(cover_data, dict) and cover_data.get('source') == 'gallery_image':
            if cover_data.get('image_id') == image_id or cover_data.get('url') == image_data.get('url'):
                cover_ref.delete()

        return jsonify({'success': True, 'message': 'Image deleted successfully'})

    except Exception as e:
        print(f"Error deleting gallery image: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


def _extract_gallery_cover(conference):
    """Return (cover_url, source, image_id) for a conference's /galleries card cover."""
    if not isinstance(conference, dict):
        return '', 'default', ''

    cover_data = conference.get('gallery_cover')
    if isinstance(cover_data, dict) and cover_data.get('url'):
        return (
            cover_data.get('url', ''),
            cover_data.get('source') or 'upload',
            cover_data.get('image_id') or '',
        )
    if isinstance(cover_data, str) and cover_data.strip():
        return cover_data.strip(), 'url', ''

    legacy_cover = conference.get('gallery_cover_image') or conference.get('hero_image') or ''
    if isinstance(legacy_cover, str) and legacy_cover.strip():
        return legacy_cover.strip(), 'url', ''

    return '', 'default', ''


def _delete_gallery_cover_blob(cover_data):
    """Delete a dedicated uploaded gallery cover image from Firebase Storage, if any."""
    if not isinstance(cover_data, dict):
        return
    if cover_data.get('source') != 'upload':
        return
    storage_path = cover_data.get('storage_path')
    if not storage_path:
        return
    try:
        bucket = get_firebase_storage_bucket()
        blob = bucket.blob(storage_path)
        blob.delete()
    except Exception as e:
        print(f"Warning: Could not delete previous gallery cover blob {storage_path}: {e}")


def _is_safe_gallery_cover_url(url):
    """Allow http(s) URLs and site-relative paths, rejecting unsafe schemes."""
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip()
    return (
        cleaned.startswith('https://')
        or cleaned.startswith('http://')
        or (cleaned.startswith('/') and not cleaned.startswith('//'))
    )


@app.route('/admin/conference-galleries/<conference_id>/cover', methods=['GET'])
@login_required
@admin_required
def get_gallery_cover(conference_id):
    """Get the current /galleries card cover image metadata for a conference."""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            return jsonify({'success': False, 'error': 'Conference not found'}), 404

        cover_url, source, image_id = _extract_gallery_cover(conference)
        banner_url = ((conference.get('basic_info') or {}).get('image_url') or '').strip()

        return jsonify({
            'success': True,
            'has_custom_cover': bool(cover_url),
            'cover_url': cover_url,
            'source': source,
            'image_id': image_id,
            'conference_banner_url': banner_url,
        })
    except Exception as e:
        print(f"Error getting gallery cover: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/admin/conference-galleries/<conference_id>/cover', methods=['POST'])
@login_required
@admin_required
def set_gallery_cover(conference_id):
    """Set the /galleries card cover image via file upload, existing gallery photo, or URL."""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            return jsonify({'success': False, 'error': 'Conference not found'}), 404

        cover_ref = db.reference(f'conferences/{conference_id}/gallery_cover')
        previous_cover = cover_ref.get()
        now_iso = datetime.now().isoformat()
        updated_by = getattr(current_user, 'email', 'admin')

        # 1) Uploaded image file
        if 'image' in request.files and request.files['image'].filename:
            file = request.files['image']
            if not allowed_image_file(file.filename):
                return jsonify({'success': False, 'error': 'Invalid image file type'}), 400

            filename = secure_filename(
                f"cover_{conference_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{file.filename}"
            )
            storage_path = f"gallery/{conference_id}/cover/{filename}"

            try:
                bucket = get_firebase_storage_bucket()
                blob = bucket.blob(storage_path)
                file.seek(0)
                content_type = getattr(file, 'content_type', None) or 'image/jpeg'
                blob.upload_from_file(file, content_type=content_type)
                blob.make_public()
                image_url = blob.public_url
            except Exception as upload_err:
                print(f"Firebase Storage upload failed for gallery cover: {upload_err}")
                return jsonify({'success': False, 'error': f'Storage upload failed: {str(upload_err)}'}), 500

            new_cover = {
                'url': image_url,
                'source': 'upload',
                'storage_path': storage_path,
                'filename': filename,
                'original_name': file.filename,
                'updated_at': now_iso,
                'updated_by': updated_by,
            }
            cover_ref.set(new_cover)
            _delete_gallery_cover_blob(previous_cover)

            return jsonify({
                'success': True,
                'message': 'Gallery card cover uploaded successfully',
                'cover_url': image_url,
                'source': 'upload',
                'image_id': '',
            })

        # JSON or form payload for existing gallery image or URL
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            payload = request.form.to_dict() if request.form else {}

        image_id = (payload.get('image_id') or '').strip()
        cover_url = (payload.get('cover_url') or '').strip()

        # 2) Existing gallery image
        if image_id:
            image_data = db.reference(f'conferences/{conference_id}/gallery/{image_id}').get()
            if not isinstance(image_data, dict) or not image_data.get('url'):
                return jsonify({'success': False, 'error': 'Gallery image not found'}), 404

            new_cover = {
                'url': image_data['url'],
                'source': 'gallery_image',
                'image_id': image_id,
                'updated_at': now_iso,
                'updated_by': updated_by,
            }
            cover_ref.set(new_cover)
            _delete_gallery_cover_blob(previous_cover)

            return jsonify({
                'success': True,
                'message': 'Gallery card cover updated from gallery photo',
                'cover_url': image_data['url'],
                'source': 'gallery_image',
                'image_id': image_id,
            })

        # 3) Custom URL
        if cover_url:
            if not _is_safe_gallery_cover_url(cover_url):
                return jsonify({
                    'success': False,
                    'error': 'Please provide a valid http(s):// URL or site-relative /static/... path',
                }), 400

            new_cover = {
                'url': cover_url,
                'source': 'url',
                'updated_at': now_iso,
                'updated_by': updated_by,
            }
            cover_ref.set(new_cover)
            _delete_gallery_cover_blob(previous_cover)

            return jsonify({
                'success': True,
                'message': 'Gallery card cover URL saved successfully',
                'cover_url': cover_url,
                'source': 'url',
                'image_id': '',
            })

        return jsonify({'success': False, 'error': 'No image file, gallery photo ID, or URL provided'}), 400

    except Exception as e:
        print(f"Error setting gallery cover: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/admin/conference-galleries/<conference_id>/cover', methods=['DELETE'])
@login_required
@admin_required
def reset_gallery_cover(conference_id):
    """Reset the /galleries card cover image back to the default fallback."""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            return jsonify({'success': False, 'error': 'Conference not found'}), 404

        cover_ref = db.reference(f'conferences/{conference_id}/gallery_cover')
        previous_cover = cover_ref.get()
        _delete_gallery_cover_blob(previous_cover)
        cover_ref.delete()

        # Clear any legacy cover fields if present so reset actually reverts to default
        db.reference(f'conferences/{conference_id}/gallery_cover_image').delete()
        db.reference(f'conferences/{conference_id}/hero_image').delete()

        return jsonify({
            'success': True,
            'message': 'Gallery card cover reset to default',
        })
    except Exception as e:
        print(f"Error resetting gallery cover: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/videos', methods=['GET'])
@login_required
@admin_required
def get_gallery_videos(conference_id):
    """Get all videos for a conference gallery"""
    try:
        videos_ref = db.reference(f'conferences/{conference_id}/gallery_videos')
        videos = videos_ref.get() or {}

        videos_list = []
        for video_id, video_data in videos.items():
            if isinstance(video_data, dict):
                video_data['video_id'] = video_id
                videos_list.append(video_data)

        videos_list.sort(key=lambda x: x.get('uploaded_at', ''), reverse=True)
        return jsonify(videos_list)
    except Exception as e:
        print(f"Error getting gallery videos: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/videos/upload', methods=['POST'])
@login_required
@admin_required
def upload_gallery_video(conference_id):
    """Upload one or more video files to a conference gallery"""
    try:
        files = request.files.getlist('video')
        if not files or all(f.filename == '' for f in files):
            return jsonify({'success': False, 'error': 'No video file selected'}), 400

        title = (request.form.get('title') or '').strip()
        uploaded_videos = []
        bucket = storage.bucket()
        videos_ref = db.reference(f'conferences/{conference_id}/gallery_videos')

        for file in files:
            if not file or file.filename == '':
                continue
            if not allowed_video_file(file.filename):
                return jsonify({'success': False, 'error': f'Unsupported video format: {file.filename}. Allowed: MP4, WebM, MOV, OGG, M4V'}), 400

            filename = secure_filename(f"{conference_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{file.filename}")
            file_path = f"gallery/{conference_id}/videos/{filename}"

            file.seek(0, os.SEEK_END)
            file_size = file.tell()
            file.seek(0)

            content_type = file.content_type or mimetypes.guess_type(file.filename)[0] or 'video/mp4'
            blob = bucket.blob(file_path)
            blob.upload_from_file(file, content_type=content_type)
            blob.make_public()
            video_url = blob.public_url

            video_data = {
                'source_type': 'upload',
                'title': title,
                'filename': filename,
                'original_name': file.filename,
                'url': video_url,
                'uploaded_by': current_user.email,
                'uploaded_at': datetime.now().isoformat(),
                'conference_id': conference_id,
                'file_size': file_size,
                'content_type': content_type
            }
            new_ref = videos_ref.push(video_data)
            uploaded_videos.append({'video_id': new_ref.key, 'url': video_url})

        return jsonify({
            'success': True,
            'message': f'Uploaded {len(uploaded_videos)} video(s) successfully',
            'videos': uploaded_videos
        })
    except Exception as e:
        print(f"Error uploading gallery video: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/videos/youtube', methods=['POST'])
@login_required
@admin_required
def add_gallery_youtube_video(conference_id):
    """Add a YouTube video link to a conference gallery"""
    try:
        data = request.get_json(silent=True) or request.form
        youtube_url = (data.get('youtube_url') or '').strip()
        title = (data.get('title') or '').strip()

        if not youtube_url:
            return jsonify({'success': False, 'error': 'Please provide a YouTube link'}), 400

        youtube_id = extract_youtube_id(youtube_url)
        if not youtube_id:
            return jsonify({'success': False, 'error': 'Invalid YouTube link. Please paste a valid YouTube video URL.'}), 400

        embed_url = f"https://www.youtube.com/embed/{youtube_id}"
        watch_url = f"https://www.youtube.com/watch?v={youtube_id}"
        thumbnail_url = f"https://img.youtube.com/vi/{youtube_id}/hqdefault.jpg"

        video_data = {
            'source_type': 'youtube',
            'title': title,
            'youtube_id': youtube_id,
            'youtube_url': youtube_url,
            'embed_url': embed_url,
            'watch_url': watch_url,
            'thumbnail_url': thumbnail_url,
            'uploaded_by': current_user.email,
            'uploaded_at': datetime.now().isoformat(),
            'conference_id': conference_id
        }

        videos_ref = db.reference(f'conferences/{conference_id}/gallery_videos')
        new_ref = videos_ref.push(video_data)

        return jsonify({
            'success': True,
            'message': 'YouTube video added successfully',
            'video_id': new_ref.key,
            'youtube_id': youtube_id,
            'embed_url': embed_url,
            'watch_url': watch_url
        })
    except Exception as e:
        print(f"Error adding YouTube video: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/videos/<video_id>', methods=['DELETE'])
@login_required
@admin_required
def delete_gallery_video(conference_id, video_id):
    """Delete a video from a conference gallery"""
    try:
        video_ref = db.reference(f'conferences/{conference_id}/gallery_videos/{video_id}')
        video_data = video_ref.get()

        if not video_data:
            return jsonify({'success': False, 'error': 'Video not found'}), 404

        if video_data.get('source_type') == 'upload' and video_data.get('filename'):
            try:
                bucket = storage.bucket()
                blob = bucket.blob(f"gallery/{conference_id}/videos/{video_data['filename']}")
                blob.delete()
            except Exception as e:
                print(f"Error deleting video from storage: {e}")

        video_ref.delete()
        return jsonify({'success': True, 'message': 'Video deleted successfully'})
    except Exception as e:
        print(f"Error deleting gallery video: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/conference-galleries/<conference_id>/images')
def get_public_gallery_images(conference_id):
    """Get all images for a conference gallery (public access)"""
    try:
        # Check if conference exists and gallery is enabled
        conference = get_conference_data(conference_id)
        if not conference:
            return jsonify([])

        if not conference.get('settings', {}).get('gallery_enabled', True):
            return jsonify([])

        gallery_ref = db.reference(f'conferences/{conference_id}/gallery')
        images = gallery_ref.get() or {}

        # Convert to list and sort by upload date
        images_list = []
        for image_id, image_data in images.items():
            image_data['image_id'] = image_id
            images_list.append(image_data)

        images_list.sort(key=lambda x: x.get('uploaded_at', ''), reverse=True)

        response = jsonify(images_list)

        # Prevent caching to ensure visibility changes are reflected immediately
        response.cache_control.no_cache = True
        response.cache_control.no_store = True
        response.cache_control.must_revalidate = True
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'

        return response

    except Exception as e:
        print(f"Error getting public gallery images: {e}")
        response = jsonify([])
        response.cache_control.no_cache = True
        response.cache_control.no_store = True
        response.cache_control.must_revalidate = True
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
        return response

@app.route('/galleries')
def galleries():
    """Public gallery view showing all conference galleries"""
    try:
        conferences = get_all_conferences()

        # Filter conferences to only show those with enabled galleries
        visible_conferences = {}
        for conf_id, conference in conferences.items():
            # Check if gallery is explicitly disabled, otherwise show it (default to True for backward compatibility)
            settings = conference.get('settings', {})
            gallery_enabled = settings.get('gallery_enabled', True)  # Default to True

            if gallery_enabled:
                # Add gradient colors for visual variety
                gradient_colors = conference.get('gradient_colors', generate_gradient_colors(conf_id))
                conference['gradient_colors'] = gradient_colors
                
                # Include gallery summary if available
                gallery_summary = conference.get('gallery_summary')
                if gallery_summary:
                    conference['gallery_summary'] = gallery_summary
                
                visible_conferences[conf_id] = conference

        response = make_response(render_template('galleries.html',
                                               conferences=visible_conferences,
                                               site_design=get_site_design()))

        # Prevent caching to ensure visibility changes are reflected immediately
        response.cache_control.no_cache = True
        response.cache_control.no_store = True
        response.cache_control.must_revalidate = True
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'

        return response
    except Exception as e:
        print(f"Error loading galleries: {e}")
        return render_template('galleries.html',
                             conferences={},
                             site_design=get_site_design())

@app.route('/galleries/<conference_id>')
def conference_gallery(conference_id):
    """View gallery for a specific conference"""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            flash('Conference not found', 'danger')
            return redirect(url_for('galleries'))

        # Check if gallery is enabled for this conference
        if not conference.get('settings', {}).get('gallery_enabled', True):
            flash('Gallery is not available for this conference', 'warning')
            return redirect(url_for('galleries'))

        # Get gallery images
        gallery_ref = db.reference(f'conferences/{conference_id}/gallery')
        images = gallery_ref.get() or {}

        # Convert to list and sort by upload date
        images_list = []
        for image_id, image_data in images.items():
            image_data['image_id'] = image_id
            images_list.append(image_data)

        images_list.sort(key=lambda x: x.get('uploaded_at', ''), reverse=True)

        # Get gallery videos
        videos_ref = db.reference(f'conferences/{conference_id}/gallery_videos')
        videos_raw = videos_ref.get() or {}

        videos_list = []
        for video_id, video_data in videos_raw.items():
            if isinstance(video_data, dict):
                video_data['video_id'] = video_id
                videos_list.append(video_data)

        videos_list.sort(key=lambda x: x.get('uploaded_at', ''), reverse=True)

        # Get featured attendees
        attendees_ref = db.reference(f'conferences/{conference_id}/gallery_attendees')
        attendees = attendees_ref.get() or {}

        # Convert to list and sort by name
        attendees_list = []
        for attendee_id, attendee_data in attendees.items():
            attendee_data['attendee_id'] = attendee_id
            attendees_list.append(attendee_data)

        attendees_list.sort(key=lambda x: x.get('full_name', ''))

        response = make_response(render_template('conference_gallery.html',
                                               conference_id=conference_id,
                                               conference=conference,
                                               images=images_list,
                                               videos=videos_list,
                                               attendees=attendees_list,
                                               site_design=get_site_design()))

        # Prevent caching to ensure visibility changes are reflected immediately
        response.cache_control.no_cache = True
        response.cache_control.no_store = True
        response.cache_control.must_revalidate = True
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'

        return response
    except Exception as e:
        print(f"Error loading conference gallery: {e}")
        flash(f'Error loading gallery: {str(e)}', 'danger')
        return redirect(url_for('galleries'))

@app.route('/galleries/<conference_id>/photos/<image_id>/download')
def download_gallery_photo(conference_id, image_id):
    """Download a public conference gallery photo without exposing raw filename/extension"""
    try:
        conference = get_conference_data(conference_id)
        if not conference or not conference.get('settings', {}).get('gallery_enabled', True):
            return redirect(url_for('galleries'))

        image_ref = db.reference(f'conferences/{conference_id}/gallery/{image_id}')
        image_data = image_ref.get()
        if not image_data:
            return redirect(url_for('conference_gallery', conference_id=conference_id))

        file_bytes = None
        filename = image_data.get('filename')
        if filename:
            try:
                bucket = storage.bucket()
                blob = bucket.blob(f"gallery/{conference_id}/{filename}")
                file_bytes = blob.download_as_bytes()
            except Exception as storage_err:
                print(f"Storage blob download fallback for {image_id}: {storage_err}")

        if not file_bytes and image_data.get('url'):
            import urllib.request
            with urllib.request.urlopen(image_data['url'], timeout=15) as resp:
                file_bytes = resp.read()

        if not file_bytes:
            return redirect(url_for('conference_gallery', conference_id=conference_id))

        content_type = image_data.get('content_type') or 'image/jpeg'
        return send_file(
            BytesIO(file_bytes),
            mimetype=content_type,
            as_attachment=True,
            download_name='conference-photo'
        )
    except Exception as e:
        print(f"Error downloading gallery photo: {e}")
        return redirect(url_for('conference_gallery', conference_id=conference_id))

@app.route('/admin/conference-galleries/<conference_id>/toggle-visibility', methods=['POST'])
@login_required
@admin_required
def toggle_gallery_visibility(conference_id):
    """Toggle gallery visibility for a conference"""
    try:
        enabled = request.form.get('enabled') == 'true'

        # Update conference settings
        conference_ref = db.reference(f'conferences/{conference_id}')
        conference_ref.child('settings').child('gallery_enabled').set(enabled)

        return jsonify({'success': True, 'message': 'Gallery visibility updated'})

    except Exception as e:
        print(f"Error toggling gallery visibility: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/summary', methods=['POST'])
@login_required
@admin_required
def save_gallery_summary(conference_id):
    """Save gallery summary and description for a conference"""
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({'success': False, 'error': 'No data provided'}), 400
            
        summary = data.get('summary', '').strip()
        description = data.get('description', '').strip()
        show_summary_public = data.get('show_summary_public', True)  # Default to True if not provided
        show_description_public = data.get('show_description_public', True)  # Default to True if not provided
        
        # Backward compatibility: if old show_public exists, use it for both
        if 'show_public' in data and 'show_summary_public' not in data and 'show_description_public' not in data:
            show_summary_public = data.get('show_public', True)
            show_description_public = data.get('show_public', True)
        
        # Validate summary length
        if len(summary) > 500:
            return jsonify({'success': False, 'error': 'Summary must be 500 characters or less'}), 400
        
        # Prepare summary data
        summary_data = {
            'summary': summary,
            'description': description,
            'show_summary_public': show_summary_public,
            'show_description_public': show_description_public,
            'updated_at': datetime.now().isoformat(),
            'updated_by': session.get('user_id', 'unknown')
        }
        
        # Save to Firebase
        summary_ref = db.reference(f'conferences/{conference_id}/gallery_summary')
        summary_ref.set(summary_data)
        
        print(f"Gallery summary saved for conference {conference_id}")
        return jsonify({'success': True, 'message': 'Gallery summary saved successfully'})
        
    except Exception as e:
        print(f"Error saving gallery summary: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/summary', methods=['GET'])
@login_required
@admin_required
def get_gallery_summary(conference_id):
    """Get gallery summary and description for a conference"""
    try:
        summary_ref = db.reference(f'conferences/{conference_id}/gallery_summary')
        summary_data = summary_ref.get()
        
        if not summary_data:
            return jsonify({'summary': '', 'description': ''})
        
        return jsonify({
            'summary': summary_data.get('summary', ''),
            'description': summary_data.get('description', ''),
            'updated_at': summary_data.get('updated_at'),
            'updated_by': summary_data.get('updated_by')
        })
        
    except Exception as e:
        print(f"Error getting gallery summary: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/attendees')
@login_required
@admin_required
def manage_attendee_gallery(conference_id):
    """Manage attendees featured in conference gallery"""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            flash('Conference not found', 'danger')
            return redirect(url_for('admin_conference_galleries'))

        # Get all registrations for this conference
        registrations_ref = db.reference('registrations')
        all_registrations = registrations_ref.get() or {}

        # Filter registrations for this conference (we need to add conference_id to registrations)
        conference_registrations = {}
        for reg_id, reg_data in all_registrations.items():
            # For now, we'll get all registrations and filter by user conference association
            # This will be improved when we add conference_id to registration records
            if reg_data.get('user_id'):
                conference_registrations[reg_id] = reg_data

        # Get featured attendees in gallery
        gallery_attendees_ref = db.reference(f'conferences/{conference_id}/gallery_attendees')
        featured_attendees = gallery_attendees_ref.get() or {}

        # Get user details for all registrations and featured attendees
        users_ref = db.reference('users')
        users = users_ref.get() or {}

        # Enhance registration data with user info
        enhanced_registrations = {}
        for reg_id, reg_data in conference_registrations.items():
            user_id = reg_data.get('user_id')
            if user_id and user_id in users:
                user_info = users[user_id].copy()
                user_info['user_id'] = user_id  # Explicitly add user_id
                user_info['registration_id'] = reg_id
                user_info['registration_data'] = reg_data
                enhanced_registrations[reg_id] = user_info

        # Enhance featured attendees with user info (including standalone/manually added profiles)
        enhanced_featured = {}
        for attendee_id, attendee_data in featured_attendees.items():
            if not isinstance(attendee_data, dict):
                continue
            user_id = attendee_data.get('user_id')
            if user_id and user_id in users:
                user_info = users[user_id].copy()
                # Preserve gallery-specific overrides (name, bio, photo_url, etc.)
                for key, val in attendee_data.items():
                    if val not in (None, ''):
                        user_info[key] = val
                user_info['user_id'] = user_id  # Explicitly add user_id
            else:
                user_info = attendee_data.copy()
                user_info.setdefault('user_id', '')
            user_info['gallery_attendee_id'] = attendee_id
            user_info['gallery_data'] = attendee_data
            enhanced_featured[attendee_id] = user_info

        return render_template('admin/conference_galleries_attendees.html',
                             conference=conference,
                             conference_id=conference_id,
                             available_attendees=enhanced_registrations,
                             featured_attendees=enhanced_featured,
                             site_design=get_site_design())

    except Exception as e:
        print(f"Error loading attendee gallery management: {e}")
        flash(f'Error loading attendee gallery management: {str(e)}', 'danger')
        return redirect(url_for('admin_conference_galleries'))

@app.route('/admin/conference-galleries/<conference_id>/attendees/add', methods=['POST'])
@login_required
@admin_required
def add_attendee_to_gallery(conference_id):
    """Add an attendee to the conference gallery"""
    try:
        print(f"DEBUG: Add attendee request received for conference {conference_id}")
        print(f"DEBUG: Current user: {current_user.id if current_user.is_authenticated else 'Not authenticated'}")
        print(f"DEBUG: Is admin: {current_user.is_admin if current_user.is_authenticated else 'N/A'}")
        print(f"DEBUG: Request method: {request.method}")
        print(f"DEBUG: Form data: {dict(request.form)}")

        user_id = request.form.get('user_id')
        registration_id = request.form.get('registration_id')

        if not user_id:
            print("DEBUG: No user_id provided in form data")
            return jsonify({'success': False, 'error': 'User ID is required'}), 400

        # Get user information
        user_ref = db.reference(f'users/{user_id}')
        user_data = user_ref.get()

        if not user_data:
            return jsonify({'success': False, 'error': 'User not found'}), 404

        # Create attendee gallery entry
        attendee_data = {
            'user_id': user_id,
            'registration_id': registration_id,
            'full_name': user_data.get('full_name', ''),
            'institution': user_data.get('institution', ''),
            'department': user_data.get('department', ''),
            'title': user_data.get('title', ''),
            'country': user_data.get('country', ''),
            'city': user_data.get('city', ''),
            'bio': user_data.get('bio', ''),
            'website': user_data.get('website', ''),
            'photo_url': user_data.get('photo_url', ''),  # Profile photo if available
            'added_by': current_user.email,
            'added_at': datetime.now().isoformat()
        }

        # Add to gallery attendees
        gallery_attendees_ref = db.reference(f'conferences/{conference_id}/gallery_attendees')
        new_attendee_ref = gallery_attendees_ref.push(attendee_data)

        return jsonify({
            'success': True,
            'message': 'Attendee added to gallery successfully',
            'attendee_id': new_attendee_ref.key
        })

    except Exception as e:
        print(f"Error adding attendee to gallery: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/attendees/create', methods=['POST'])
@login_required
@admin_required
def create_gallery_profile(conference_id):
    """Create a new attendee/speaker profile with optional photo attachment directly from admin panel"""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            return jsonify({'success': False, 'error': 'Conference not found'}), 404

        full_name = request.form.get('full_name', '').strip()
        if not full_name:
            return jsonify({'success': False, 'error': 'Full name is required'}), 400

        title = request.form.get('title', '').strip()
        institution = request.form.get('institution', '').strip()
        department = request.form.get('department', '').strip()
        country = request.form.get('country', '').strip()
        city = request.form.get('city', '').strip()
        bio = request.form.get('bio', '').strip()
        website = request.form.get('website', '').strip()
        also_add_to_photos = request.form.get('add_to_photos', 'false').lower() in ('true', '1', 'on', 'yes')

        photo_url = ''
        file = request.files.get('photo')
        if file and file.filename != '':
            if not allowed_image_file(file.filename):
                return jsonify({'success': False, 'error': 'Invalid image file type. Allowed: png, jpg, jpeg, gif, webp'}), 400

            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            filename = secure_filename(f"attendee_{timestamp}_{file.filename}")
            file_bytes = file.read()
            file_size = len(file_bytes)
            content_type = file.content_type or 'image/jpeg'

            # Store attendee portrait under dedicated attendees/ prefix so deleting conference photos never breaks avatars
            attendee_blob_path = f"attendees/{conference_id}/{filename}"
            bucket = storage.bucket()
            attendee_blob = bucket.blob(attendee_blob_path)
            attendee_blob.upload_from_string(file_bytes, content_type=content_type)
            attendee_blob.make_public()
            photo_url = attendee_blob.public_url

            if also_add_to_photos:
                gallery_filename = secure_filename(f"{conference_id}_{timestamp}_{file.filename}")
                gallery_blob_path = f"gallery/{conference_id}/{gallery_filename}"
                gallery_blob = bucket.blob(gallery_blob_path)
                gallery_blob.upload_from_string(file_bytes, content_type=content_type)
                gallery_blob.make_public()
                photo_entry = {
                    'filename': gallery_filename,
                    'original_name': f"{full_name} - Profile Photograph",
                    'url': gallery_blob.public_url,
                    'uploaded_by': current_user.email,
                    'uploaded_at': datetime.now().isoformat(),
                    'conference_id': conference_id,
                    'file_size': file_size,
                    'content_type': content_type
                }
                gallery_ref = db.reference(f'conferences/{conference_id}/gallery')
                gallery_ref.push(photo_entry)

        attendee_data = {
            'full_name': full_name,
            'title': title,
            'institution': institution,
            'department': department,
            'country': country,
            'city': city,
            'bio': bio,
            'website': website,
            'photo_url': photo_url,
            'added_by': current_user.email,
            'added_at': datetime.now().isoformat()
        }

        gallery_attendees_ref = db.reference(f'conferences/{conference_id}/gallery_attendees')
        new_ref = gallery_attendees_ref.push(attendee_data)

        return jsonify({
            'success': True,
            'message': 'Profile added to gallery successfully',
            'attendee_id': new_ref.key,
            'photo_url': photo_url
        })
    except Exception as e:
        print(f"Error creating gallery profile: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/attendees/<attendee_id>/remove', methods=['POST'])
@login_required
@admin_required
def remove_attendee_from_gallery(conference_id, attendee_id):
    """Remove an attendee from the conference gallery"""
    try:
        print(f"DEBUG: Remove attendee request received for conference {conference_id}, attendee {attendee_id}")
        print(f"DEBUG: Current user: {current_user.id if current_user.is_authenticated else 'Not authenticated'}")
        print(f"DEBUG: Is admin: {current_user.is_admin if current_user.is_authenticated else 'N/A'}")

        # Remove attendee from gallery
        attendee_ref = db.reference(f'conferences/{conference_id}/gallery_attendees/{attendee_id}')
        attendee_ref.delete()

        print(f"DEBUG: Attendee {attendee_id} removed successfully")
        return jsonify({'success': True, 'message': 'Attendee removed from gallery successfully'})

    except Exception as e:
        print(f"Error removing attendee from gallery: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/attendees/<attendee_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_attendee_info(conference_id, attendee_id):
    """Edit attendee information in the gallery"""
    try:
        if request.method == 'GET':
            # Get attendee data for editing
            attendee_ref = db.reference(f'conferences/{conference_id}/gallery_attendees/{attendee_id}')
            attendee_data = attendee_ref.get()

            if not attendee_data:
                flash('Attendee not found', 'danger')
                return redirect(url_for('manage_attendee_gallery', conference_id=conference_id))

            return jsonify(attendee_data)

        elif request.method == 'POST':
            # Update attendee information
            print(f"DEBUG: Edit attendee request received for conference {conference_id}, attendee {attendee_id}")

            attendee_ref = db.reference(f'conferences/{conference_id}/gallery_attendees/{attendee_id}')
            attendee_data = attendee_ref.get() or {}

            # Get updated data from form
            updated_data = {
                'full_name': request.form.get('full_name', '').strip(),
                'institution': request.form.get('institution', '').strip(),
                'department': request.form.get('department', '').strip(),
                'title': request.form.get('title', '').strip(),
                'country': request.form.get('country', '').strip(),
                'city': request.form.get('city', '').strip(),
                'bio': request.form.get('bio', '').strip(),
                'website': request.form.get('website', '').strip(),
                'updated_by': current_user.email,
                'updated_at': datetime.now().isoformat()
            }

            # Check if new photo was uploaded
            file = request.files.get('photo')
            if file and file.filename != '':
                if allowed_image_file(file.filename):
                    filename = secure_filename(f"attendee_{attendee_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{file.filename}")
                    file_path = f"attendees/{conference_id}/{filename}"
                    file.seek(0)

                    bucket = storage.bucket()
                    blob = bucket.blob(file_path)
                    blob.upload_from_file(file, content_type=file.content_type)
                    blob.make_public()
                    updated_data['photo_url'] = blob.public_url
            elif request.form.get('remove_photo') == 'true':
                updated_data['photo_url'] = ''

            # Update in Firebase
            attendee_ref.update(updated_data)

            print(f"DEBUG: Attendee {attendee_id} updated successfully")
            return jsonify({'success': True, 'message': 'Attendee information updated successfully', 'photo_url': updated_data.get('photo_url')})

    except Exception as e:
        print(f"Error editing attendee information: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/attendees/<attendee_id>/upload-photo', methods=['POST'])
@login_required
@admin_required
def upload_attendee_photo(conference_id, attendee_id):
    """Upload or update attendee profile photo"""
    try:
        print(f"DEBUG: Upload photo request received for conference {conference_id}, attendee {attendee_id}")

        if 'photo' not in request.files:
            return jsonify({'success': False, 'error': 'No photo file provided'}), 400

        file = request.files['photo']
        if file.filename == '':
            return jsonify({'success': False, 'error': 'No file selected'}), 400

        if file and allowed_image_file(file.filename):
            # Get attendee data first
            attendee_ref = db.reference(f'conferences/{conference_id}/gallery_attendees/{attendee_id}')
            attendee_data = attendee_ref.get()

            if not attendee_data:
                return jsonify({'success': False, 'error': 'Attendee not found'}), 404

            user_id = attendee_data.get('user_id')
            identifier = user_id if user_id else attendee_id

            # Generate unique filename for attendee photo under dedicated attendees/ folder
            filename = secure_filename(f"attendee_{identifier}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{file.filename}")
            file_path = f"attendees/{conference_id}/{filename}"
            file.seek(0)

            # Upload to Firebase Storage
            bucket = storage.bucket()
            blob = bucket.blob(file_path)

            # Read file content
            blob.upload_from_file(file, content_type=file.content_type)
            blob.make_public()

            # Get public URL
            photo_url = blob.public_url
            print(f"📎 Attendee photo URL: {photo_url}")

            # Update attendee data with new photo URL
            attendee_ref.update({
                'photo_url': photo_url,
                'photo_updated_by': current_user.email,
                'photo_updated_at': datetime.now().isoformat()
            })

            # Also update the user's profile photo if they exist as a registered user
            if user_id:
                try:
                    user_ref = db.reference(f'users/{user_id}')
                    user_ref.update({'photo_url': photo_url})
                    print(f"✅ Updated user profile photo for {user_id}")
                except Exception as user_update_error:
                    print(f"Warning: Could not update user profile photo: {str(user_update_error)}")

            print(f"DEBUG: Attendee photo uploaded successfully for attendee {attendee_id}")
            return jsonify({
                'success': True,
                'message': 'Attendee photo uploaded successfully',
                'photo_url': photo_url
            })

        return jsonify({'success': False, 'error': 'Invalid file type'}), 400

    except Exception as e:
        print(f"Error uploading attendee photo: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/users/<user_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_user_info(user_id):
    """Edit user information (for available attendees)"""
    try:
        if request.method == 'GET':
            # Get user data for editing
            user_ref = db.reference(f'users/{user_id}')
            user_data = user_ref.get()

            if not user_data:
                return jsonify({'error': 'User not found'}), 404

            return jsonify(user_data)

        elif request.method == 'POST':
            # Update user information
            print(f"DEBUG: Edit user request received for user {user_id}")

            # Get updated data from form
            updated_data = {
                'full_name': request.form.get('full_name', '').strip(),
                'institution': request.form.get('institution', '').strip(),
                'department': request.form.get('department', '').strip(),
                'title': request.form.get('title', '').strip(),
                'country': request.form.get('country', '').strip(),
                'city': request.form.get('city', '').strip(),
                'bio': request.form.get('bio', '').strip(),
                'website': request.form.get('website', '').strip(),
                'updated_by': current_user.email,
                'updated_at': datetime.now().isoformat()
            }

            # Remove empty fields
            updated_data = {k: v for k, v in updated_data.items() if v}

            # Update in Firebase
            user_ref = db.reference(f'users/{user_id}')
            user_ref.update(updated_data)

            print(f"DEBUG: User {user_id} updated successfully")
            return jsonify({'success': True, 'message': 'User information updated successfully'})

    except Exception as e:
        print(f"Error editing user information: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/users/<user_id>/upload-photo', methods=['POST'])
@login_required
@admin_required
def upload_user_photo(user_id):
    """Upload or update user profile photo"""
    try:
        print(f"DEBUG: Upload user photo request received for user {user_id}")

        if 'photo' not in request.files:
            return jsonify({'success': False, 'error': 'No photo file provided'}), 400

        file = request.files['photo']
        if file.filename == '':
            return jsonify({'success': False, 'error': 'No file selected'}), 400

        if file and allowed_image_file(file.filename):
            # Generate unique filename for user photo
            filename = secure_filename(f"user_{user_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{file.filename}")
            file_path = f"users/{filename}"

            # Upload to Firebase Storage
            bucket = storage.bucket()
            blob = bucket.blob(file_path)

            # Read file content
            file.seek(0)
            blob.upload_from_file(file, content_type=file.content_type)
            blob.make_public()

            # Get public URL
            photo_url = blob.public_url
            print(f"📎 User photo URL: {photo_url}")

            # Update user data with new photo URL
            user_ref = db.reference(f'users/{user_id}')
            user_ref.update({
                'photo_url': photo_url,
                'photo_updated_by': current_user.email,
                'photo_updated_at': datetime.now().isoformat()
            })

            print(f"DEBUG: User photo uploaded successfully for user {user_id}")
            return jsonify({
                'success': True,
                'message': 'User photo uploaded successfully',
                'photo_url': photo_url
            })

        return jsonify({'success': False, 'error': 'Invalid file type'}), 400

    except Exception as e:
        print(f"Error uploading user photo: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/users/<user_id>/delete-photo', methods=['POST'])
@login_required
@admin_required
def delete_user_photo(user_id):
    """Delete user profile photo"""
    try:
        print(f"DEBUG: Delete user photo request received for user {user_id}")

        # Get user data
        user_ref = db.reference(f'users/{user_id}')
        user_data = user_ref.get()

        if not user_data:
            return jsonify({'success': False, 'error': 'User not found'}), 404

        photo_url = user_data.get('photo_url')
        if not photo_url:
            return jsonify({'success': False, 'error': 'No photo to delete'}), 400

        # Extract filename from URL
        try:
            # Parse Firebase Storage URL to get file path
            url_parts = photo_url.split('/')
            bucket_name = url_parts[3]  # storage.googleapis.com
            file_path = '/'.join(url_parts[4:])  # everything after bucket

            # Delete from Firebase Storage
            bucket = storage.bucket()
            blob = bucket.blob(file_path)
            blob.delete()
            print(f"✅ Deleted photo from storage: {file_path}")

        except Exception as storage_error:
            print(f"Warning: Could not delete photo from storage: {str(storage_error)}")

        # Remove photo URL from user data
        user_ref.update({
            'photo_url': None,
            'photo_updated_by': current_user.email,
            'photo_updated_at': datetime.now().isoformat()
        })

        print(f"DEBUG: User photo deleted successfully for user {user_id}")
        return jsonify({'success': True, 'message': 'User photo deleted successfully'})

    except Exception as e:
        print(f"Error deleting user photo: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conference-galleries/<conference_id>/attendees/<attendee_id>/delete-photo', methods=['POST'])
@login_required
@admin_required
def delete_attendee_photo(conference_id, attendee_id):
    """Delete attendee profile photo"""
    try:
        print(f"DEBUG: Delete photo request received for conference {conference_id}, attendee {attendee_id}")

        # Get attendee data
        attendee_ref = db.reference(f'conferences/{conference_id}/gallery_attendees/{attendee_id}')
        attendee_data = attendee_ref.get()

        if not attendee_data:
            return jsonify({'success': False, 'error': 'Attendee not found'}), 404

        photo_url = attendee_data.get('photo_url')
        if not photo_url:
            return jsonify({'success': False, 'error': 'No photo to delete'}), 400

        # Extract filename from URL
        try:
            # Parse Firebase Storage URL to get file path
            # URL format: https://storage.googleapis.com/{bucket}/{path}
            url_parts = photo_url.split('/')
            bucket_name = url_parts[3]  # storage.googleapis.com
            file_path = '/'.join(url_parts[4:])  # everything after bucket

            # Delete from Firebase Storage
            bucket = storage.bucket()
            blob = bucket.blob(file_path)
            blob.delete()
            print(f"✅ Deleted photo from storage: {file_path}")

        except Exception as storage_error:
            print(f"Warning: Could not delete photo from storage: {str(storage_error)}")

        # Remove photo URL from attendee data
        attendee_ref.update({
            'photo_url': None,
            'photo_updated_by': current_user.email,
            'photo_updated_at': datetime.now().isoformat()
        })

        # Also remove from user profile
        user_id = attendee_data.get('user_id')
        if user_id:
            try:
                user_ref = db.reference(f'users/{user_id}')
                user_ref.update({'photo_url': None})
                print(f"✅ Removed photo from user profile for {user_id}")
            except Exception as user_update_error:
                print(f"Warning: Could not update user profile: {str(user_update_error)}")

        print(f"DEBUG: Attendee photo deleted successfully for attendee {attendee_id}")
        return jsonify({'success': True, 'message': 'Attendee photo deleted successfully'})

    except Exception as e:
        print(f"Error deleting attendee photo: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/clean-galleries', methods=['POST'])
@login_required
@admin_required
def clean_all_galleries():
    """Clean all gallery data from all conferences"""
    try:
        conferences = get_all_conferences()
        deleted_count = {
            'images': 0,
            'attendees': 0,
            'summaries': 0,
            'conferences': 0
        }
        
        for conf_id, conf_data in conferences.items():
            if not conf_data:
                continue
                
            # Delete gallery images
            gallery_ref = db.reference(f'conferences/{conf_id}/gallery')
            gallery_images = gallery_ref.get() or {}
            if gallery_images:
                # Delete images from Firebase Storage first
                try:
                    bucket = storage.bucket()
                    for image_id, image_data in gallery_images.items():
                        filename = image_data.get('filename')
                        if filename:
                            try:
                                blob = bucket.blob(f"gallery/{conf_id}/{filename}")
                                blob.delete()
                            except Exception as e:
                                print(f"Warning: Could not delete image {filename} from storage: {e}")
                except Exception as e:
                    print(f"Warning: Error accessing storage: {e}")
                
                # Delete from database
                gallery_ref.delete()
                deleted_count['images'] += len(gallery_images)
            
            # Delete gallery attendees
            attendees_ref = db.reference(f'conferences/{conf_id}/gallery_attendees')
            attendees = attendees_ref.get() or {}
            if attendees:
                # Delete attendee photos from storage
                try:
                    bucket = storage.bucket()
                    for attendee_id, attendee_data in attendees.items():
                        photo_url = attendee_data.get('photo_url')
                        if photo_url:
                            try:
                                # Extract file path from URL
                                url_parts = photo_url.split('/')
                                if len(url_parts) > 4:
                                    file_path = '/'.join(url_parts[4:])
                                    blob = bucket.blob(file_path)
                                    blob.delete()
                            except Exception as e:
                                print(f"Warning: Could not delete attendee photo: {e}")
                except Exception as e:
                    print(f"Warning: Error accessing storage for attendees: {e}")
                
                # Delete from database
                attendees_ref.delete()
                deleted_count['attendees'] += len(attendees)
            
            # Delete gallery videos
            videos_ref = db.reference(f'conferences/{conf_id}/gallery_videos')
            gallery_videos = videos_ref.get() or {}
            if gallery_videos:
                try:
                    bucket = storage.bucket()
                    for video_id, video_data in gallery_videos.items():
                        if isinstance(video_data, dict) and video_data.get('source_type') == 'upload' and video_data.get('filename'):
                            try:
                                blob = bucket.blob(f"gallery/{conf_id}/videos/{video_data['filename']}")
                                blob.delete()
                            except Exception as e:
                                print(f"Warning: Could not delete video {video_data.get('filename')} from storage: {e}")
                except Exception as e:
                    print(f"Warning: Error accessing storage for videos: {e}")
                videos_ref.delete()

            # Delete gallery summary
            summary_ref = db.reference(f'conferences/{conf_id}/gallery_summary')
            summary_data = summary_ref.get()
            if summary_data:
                summary_ref.delete()
                deleted_count['summaries'] += 1

            # Delete gallery cover image if present
            cover_ref = db.reference(f'conferences/{conf_id}/gallery_cover')
            cover_data = cover_ref.get()
            if cover_data:
                _delete_gallery_cover_blob(cover_data)
                cover_ref.delete()
            
            if gallery_images or attendees or summary_data:
                deleted_count['conferences'] += 1
        
        flash(f'Gallery cleanup complete! Deleted {deleted_count["images"]} images, {deleted_count["attendees"]} attendees, {deleted_count["summaries"]} summaries from {deleted_count["conferences"]} conferences.', 'success')
        return redirect(url_for('admin_conference_galleries'))
        
    except Exception as e:
        print(f"Error cleaning galleries: {e}")
        import traceback
        traceback.print_exc()
        flash(f'Error cleaning galleries: {str(e)}', 'error')
        return redirect(url_for('admin_conference_galleries'))

def generate_gradient_colors(conference_id):
    """Generate unique gradient colors based on conference ID"""
    # Use conference ID to create deterministic but varied color combinations
    color_sets = [
        '#007bff, #6610f2',  # Blue to Purple
        '#28a745, #20c997',  # Green to Teal
        '#dc3545, #fd7e14',  # Red to Orange
        '#6f42c1, #e83e8c',  # Purple to Pink
        '#17a2b8, #6f42c1',  # Cyan to Purple
        '#ffc107, #fd7e14',  # Yellow to Orange
        '#28a745, #007bff',  # Green to Blue
        '#dc3545, #6f42c1',  # Red to Purple
        '#e83e8c, #dc3545',  # Pink to Red
        '#20c997, #17a2b8',  # Teal to Cyan
    ]

    # Use hash of conference ID to select color set
    import hashlib
    hash_obj = hashlib.md5(conference_id.encode())
    hash_int = int(hash_obj.hexdigest(), 16)
    color_index = hash_int % len(color_sets)

    return color_sets[color_index]

def get_all_conferences():
    """Get all conferences from Firebase"""
    try:
        conferences_ref = db.reference('conferences')
        conferences = conferences_ref.get() or {}
        return conferences
    except Exception as e:
        print(f"Error getting conferences: {e}")
        return {}

def get_user_conference_registration(user_id, conference_id):
    """Return the latest registration tuple (registration_id, data) for a user and conference."""
    try:
        registrations = db.reference('registrations').get() or {}
        matches = []

        for registration_id, registration in registrations.items():
            if (
                registration
                and registration.get('user_id') == user_id
                and registration.get('conference_id') == conference_id
            ):
                matches.append((registration_id, registration))

        if not matches:
            return None, None

        matches.sort(
            key=lambda item: (
                item[1].get('updated_at')
                or item[1].get('created_at')
                or item[1].get('submission_date')
                or ''
            ),
            reverse=True
        )
        return matches[0]
    except Exception as e:
        print(f"Error getting user conference registration: {e}")
        return None, None

def get_latest_user_conference_submission(user_id, conference_id):
    """Return the latest conference submission tuple (paper_id, data) for a user."""
    try:
        user_submissions = db.reference(f'user_paper_submissions/{user_id}').get() or {}
        matches = []

        for _, submission in user_submissions.items():
            if (
                submission
                and submission.get('conference_id') == conference_id
                and not submission.get('is_deleted')
                and (submission.get('status') or '').lower() != 'withdrawn'
            ):
                matches.append(submission)

        if not matches:
            return None, None

        matches.sort(key=lambda item: item.get('submitted_at', ''), reverse=True)
        for latest in matches:
            paper_id = latest.get('paper_id')

            paper_data = None
            if paper_id:
                paper_data = db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}').get()
                if not paper_data:
                    paper_data = db.reference(f'papers/{paper_id}').get()

            if paper_data:
                if paper_data.get('is_deleted') or (paper_data.get('status') or '').lower() == 'withdrawn':
                    continue
                paper_data['paper_id'] = paper_id
                paper_data.setdefault('status', latest.get('status', 'pending'))
                return paper_id, paper_data

            if (latest.get('status') or '').lower() == 'withdrawn':
                continue
            return paper_id, latest

        return None, None
    except Exception as e:
        print(f"Error getting latest conference submission: {e}")
        return None, None

def upsert_user_conference_submission_index(user_id, conference_id, paper_id, payload):
    """Create or update user submission index entry for a conference paper."""
    try:
        user_submissions_ref = db.reference(f'user_paper_submissions/{user_id}')
        indexed_submissions = user_submissions_ref.get() or {}

        for index_id, indexed_submission in indexed_submissions.items():
            if (
                indexed_submission
                and indexed_submission.get('conference_id') == conference_id
                and indexed_submission.get('paper_id') == paper_id
            ):
                user_submissions_ref.child(index_id).update(payload)
                return index_id

        new_ref = user_submissions_ref.push(payload)
        return new_ref.key
    except Exception as e:
        print(f"Error upserting user submission index: {e}")
        return None

def get_conference_submission_for_user(user_id, conference_id, paper_id, include_deleted=False):
    """Get a conference submission and enforce ownership checks."""
    try:
        paper = db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}').get()
        if not paper:
            return None
        if paper.get('user_id') != user_id:
            return None
        if not include_deleted and (paper.get('is_deleted') or (paper.get('status') or '').lower() == 'withdrawn'):
            return None
        return paper
    except Exception as e:
        print(f"Error getting conference submission for user: {e}")
        return None

def get_active_registration_submission(user_id, conference_id, registration_id=None):
    """Return latest active (not withdrawn/deleted) submission for a registration."""
    try:
        submissions = db.reference(f'conferences/{conference_id}/paper_submissions').get() or {}
        matches = []

        for paper_id, submission in submissions.items():
            if not submission:
                continue
            if submission.get('user_id') != user_id:
                continue
            if registration_id and submission.get('registration_id') != registration_id:
                continue
            if submission.get('is_deleted'):
                continue
            if (submission.get('status') or '').lower() == 'withdrawn':
                continue
            matches.append((paper_id, submission))

        if not matches:
            return None, None

        matches.sort(
            key=lambda item: (
                item[1].get('updated_at')
                or item[1].get('submitted_at')
                or ''
            ),
            reverse=True
        )
        return matches[0]
    except Exception as e:
        print(f"Error getting active registration submission: {e}")
        return None, None

def _safe_float(value, default=0.0):
    """Safely convert a value to float."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default

def get_latest_accepted_conference_submission(user_id, conference_id):
    """Return latest accepted conference submission tuple (paper_id, data) for a user."""
    try:
        submissions = db.reference(f'conferences/{conference_id}/paper_submissions').get() or {}
        matches = []

        for paper_id, submission in submissions.items():
            if not submission:
                continue
            if submission.get('user_id') != user_id:
                continue
            if submission.get('is_deleted'):
                continue
            if (submission.get('status') or '').lower() != 'accepted':
                continue
            matches.append((paper_id, submission))

        if not matches:
            return None, None

        matches.sort(
            key=lambda item: (
                item[1].get('updated_at')
                or item[1].get('submitted_at')
                or ''
            ),
            reverse=True
        )
        return matches[0]
    except Exception as e:
        print(f"Error getting latest accepted conference submission: {e}")
        return None, None

def move_paper_submissions_for_registration_reassign(
    old_conference_id,
    new_conference_id,
    registration_id,
    user_id,
    registration,
    new_conference,
    admin_email,
):
    """Move conference paper_submissions rows linked to this registration from old conference to new.

    Without this, only the registration record moves; admin submissions still list the paper under the
    wrong conference and workflow/pricing see no submissions in the target conference.
    """
    moved_ids = []
    try:
        if (
            not old_conference_id
            or not new_conference_id
            or old_conference_id == new_conference_id
            or not user_id
        ):
            return moved_ids

        old_papers = (
            db.reference(f'conferences/{old_conference_id}/paper_submissions').get() or {}
        )
        new_name = (new_conference.get('basic_info') or {}).get('name', 'Conference')
        linked_ids = set()
        for key in ('paper_submission_id', 'paper_id'):
            val = registration.get(key)
            if val is not None and str(val).strip():
                linked_ids.add(str(val).strip())

        for paper_id, paper in old_papers.items():
            if not paper:
                continue
            if paper.get('user_id') != user_id:
                continue

            pr = (paper.get('registration_id') or '').strip()
            match_reg = pr == registration_id
            match_id = paper_id in linked_ids
            if not match_reg and not match_id:
                continue

            new_path = db.reference(f'conferences/{new_conference_id}/paper_submissions/{paper_id}')
            if new_path.get():
                print(
                    f"[reassign] Target already has paper {paper_id}; not overwriting. "
                    'Manual cleanup may be needed.'
                )
                continue

            now_iso = datetime.now().isoformat()
            new_paper = dict(paper)
            new_paper['conference_id'] = new_conference_id
            new_paper['conference_name'] = new_name
            new_paper['registration_id'] = registration_id
            new_paper['updated_at'] = now_iso
            new_paper['reassigned_from_conference_id'] = old_conference_id
            new_paper['reassigned_at'] = now_iso
            new_paper['reassigned_by'] = admin_email

            new_path.set(new_paper)
            db.reference(f'conferences/{old_conference_id}/paper_submissions/{paper_id}').delete()
            moved_ids.append(paper_id)

            user_submissions_ref = db.reference(f'user_paper_submissions/{user_id}')
            indexed = user_submissions_ref.get() or {}
            for idx_id, sub in indexed.items():
                if (
                    sub
                    and sub.get('paper_id') == paper_id
                    and sub.get('conference_id') == old_conference_id
                ):
                    user_submissions_ref.child(idx_id).update({
                        'conference_id': new_conference_id,
                        'conference_name': new_name,
                        'updated_at': now_iso,
                    })
            upsert_user_conference_submission_index(
                user_id,
                new_conference_id,
                paper_id,
                {
                    'conference_id': new_conference_id,
                    'paper_id': paper_id,
                    'registration_id': registration_id,
                    'conference_name': new_name,
                    'paper_title': new_paper.get('paper_title', 'Untitled'),
                    'status': (new_paper.get('status') or 'pending'),
                    'is_deleted': False,
                    'submitted_at': new_paper.get('submitted_at', now_iso),
                    'updated_at': now_iso,
                },
            )
            print(
                f"[reassign] Moved paper {paper_id} from conference {old_conference_id} "
                f"to {new_conference_id} (registration {registration_id})"
            )
    except Exception as e:
        print(f"Error moving paper submissions for registration reassign: {e}")
        import traceback
        traceback.print_exc()
    return moved_ids

def compute_registration_workflow_for_conference(user_id, conference_id, registration_data):
    """Recompute paper / payment-unlock fields for a user after a registration is moved to another conference."""
    if not user_id or not conference_id:
        return {}

    accepted_submission_id, accepted_submission = get_latest_accepted_conference_submission(
        user_id, conference_id
    )
    has_accepted_submission = bool(accepted_submission_id and accepted_submission)
    reg_type = registration_data.get('registration_type') or 'regular_author'
    is_delegate_type = reg_type in ['physical_delegate', 'listener']
    payment_unlocked = has_accepted_submission or is_delegate_type

    latest_submission_id, latest_submission = get_latest_user_conference_submission(
        user_id, conference_id
    )

    if has_accepted_submission:
        paper_status = 'accepted'
    elif latest_submission:
        paper_status = (latest_submission.get('status') or 'pending').lower()
    else:
        paper_status = 'not_submitted'

    if payment_unlocked:
        workflow_status = 'paper_accepted_payment_unlocked'
    elif latest_submission:
        workflow_status = 'paper_submitted_payment_locked'
    else:
        workflow_status = 'registered'

    out = {
        'payment_unlocked': payment_unlocked,
        'paper_status': paper_status,
        'workflow_status': workflow_status,
    }
    if payment_unlocked:
        out['payment_unlocked_at'] = datetime.now().isoformat()
    else:
        out['payment_unlocked_at'] = None

    if latest_submission_id:
        out['paper_submission_id'] = latest_submission_id
        out['paper_id'] = latest_submission_id
    else:
        out['paper_submission_id'] = None
        out['paper_id'] = None

    return out

def _select_registration_period_for_fees(fees):
    """Select an available registration period for fee lookup."""
    if not fees:
        return 'regular'

    current_period = get_current_registration_period()
    candidate_periods = []
    if current_period and current_period != 'closed':
        candidate_periods.append(current_period)
    candidate_periods.extend(['regular', 'early_bird', 'early', 'late'])

    for period in candidate_periods:
        period_data = fees.get(period) if isinstance(fees, dict) else None
        if isinstance(period_data, dict) and isinstance(period_data.get('fees'), dict):
            return period
    return 'regular'

def _select_default_registration_type(fees, registration_period):
    """Pick a sensible default registration type for auto-created registrations."""
    preferred_types = [
        'regular_author',
        'student_author',
        'physical_delegate',
        'listener',
        'listener'
    ]
    period_fees = ((fees or {}).get(registration_period) or {}).get('fees') or {}
    for registration_type in preferred_types:
        if registration_type in period_fees:
            return registration_type
    return 'regular_author'

def _calculate_registration_amount(fees, registration_period, registration_type):
    """Calculate registration amount from configured fees."""
    period_fees = ((fees or {}).get(registration_period) or {}).get('fees') or {}
    return _safe_float(period_fees.get(registration_type), 0.0)

def _as_bool(value):
    """Normalize booleans from mixed payload formats."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ['1', 'true', 'yes', 'on', 'y']
    return False

def get_conference_submission_count(user_id, conference_id):
    """Count active (non-withdrawn) submissions for a user in a conference."""
    try:
        submissions = db.reference(f'conferences/{conference_id}/paper_submissions').get() or {}
        count = 0
        for _, submission in submissions.items():
            if not submission:
                continue
            if submission.get('user_id') != user_id:
                continue
            if submission.get('is_deleted'):
                continue
            if (submission.get('status') or '').lower() == 'withdrawn':
                continue
            count += 1
        return count
    except Exception as e:
        print(f"Error counting conference submissions: {e}")
        return 0

def get_multi_submit_fee_info(user_id, conference_id):
    """Return extra-paper pricing info for multi submissions.
    
    The $50 extra paper fee is waived when at least one paper is accepted.
    """
    submission_count = get_conference_submission_count(user_id, conference_id)
    extra_paper_count = max(submission_count - 1, 0)

    # Check if user has at least one accepted paper -> waive extra fee
    accepted_id, accepted_data = get_latest_accepted_conference_submission(user_id, conference_id)
    fee_waived = bool(accepted_id and accepted_data)

    if fee_waived:
        extra_paper_fee_total = 0.0
    else:
        extra_paper_fee_total = round(extra_paper_count * EXTRA_PAPER_FEE_USD, 2)

    return {
        'submission_count': submission_count,
        'extra_paper_count': extra_paper_count,
        'extra_paper_fee_per_item': EXTRA_PAPER_FEE_USD,
        'extra_paper_fee_total': extra_paper_fee_total,
        'fee_waived': fee_waived,
        'fee_waived_reason': 'Paper accepted' if fee_waived else ''
    }

def _calculate_optional_additional_amount(fees, workshop=False, banquet=False):
    """Calculate configured workshop/banquet add-ons (excludes extra-paper pricing)."""
    additional_items = (fees or {}).get('additional_items') or {}
    total = 0.0

    for item_name, selected in [('workshop', workshop), ('banquet', banquet)]:
        if not _as_bool(selected):
            continue
        item_data = additional_items.get(item_name) or {}
        if item_data.get('enabled', False):
            total += _safe_float(item_data.get('fee'), 0.0)

    return round(total, 2)

def calculate_conference_registration_pricing(
    user_id,
    conference_id,
    fees,
    registration_period,
    registration_type,
    workshop=False,
    banquet=False
):
    """Calculate conference total with mandatory extra-paper surcharge for multi submissions."""
    base_amount = _calculate_registration_amount(fees, registration_period, registration_type)
    additional_amount = _calculate_optional_additional_amount(
        fees,
        workshop=workshop,
        banquet=banquet
    )
    extra_info = get_multi_submit_fee_info(user_id, conference_id)
    total_amount = round(base_amount + additional_amount + extra_info['extra_paper_fee_total'], 2)

    return {
        'base_amount': round(base_amount, 2),
        'additional_amount': additional_amount,
        'total_amount': total_amount,
        **extra_info
    }

def sync_conference_registration_pricing(registration_id, registration_data, user_id, conference_id, fees=None):
    """Persist pricing fields so dashboard/payment always use current multi-submit totals."""
    try:
        if not registration_id or not registration_data:
            return registration_data

        payment_status = (registration_data.get('payment_status') or '').lower()
        if payment_status == 'paid':
            return registration_data

        fees = fees or get_registration_fees(conference_id) or {}
        registration_period = (
            registration_data.get('registration_period')
            or _select_registration_period_for_fees(fees)
        )
        registration_type = (
            registration_data.get('registration_type')
            or _select_default_registration_type(fees, registration_period)
        )
        workshop_selected = _as_bool(registration_data.get('workshop', False))
        banquet_selected = _as_bool(registration_data.get('banquet', False))

        pricing = calculate_conference_registration_pricing(
            user_id=user_id,
            conference_id=conference_id,
            fees=fees,
            registration_period=registration_period,
            registration_type=registration_type,
            workshop=workshop_selected,
            banquet=banquet_selected
        )

        update_data = {
            'registration_period': registration_period,
            'registration_type': registration_type,
            'total_amount': pricing['total_amount'],
            'extra_paper': pricing['extra_paper_count'] > 0,
            'extra_paper_count': pricing['extra_paper_count'],
            'extra_paper_fee_per_item': pricing['extra_paper_fee_per_item'],
            'extra_paper_fee_total': pricing['extra_paper_fee_total'],
            'updated_at': datetime.now().isoformat()
        }

        db.reference(f'registrations/{registration_id}').update(update_data)
        merged = dict(registration_data)
        merged.update(update_data)
        return merged
    except Exception as e:
        print(f"Error syncing conference registration pricing: {e}")
        return registration_data

def ensure_conference_registration_for_accepted_paper(user_id, conference_id, paper_id, paper_data=None):
    """Ensure accepted conference papers have a payment-ready registration."""
    try:
        if not user_id or not conference_id or not paper_id:
            return None, None, False

        conference = get_conference_data(conference_id)
        if not conference:
            return None, None, False

        if paper_data is None:
            paper_data = db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}').get()
        if not paper_data:
            return None, None, False
        if paper_data.get('user_id') != user_id:
            return None, None, False
        if (paper_data.get('status') or '').lower() != 'accepted':
            return None, None, False

        now_iso = datetime.now().isoformat()
        fees = get_registration_fees(conference_id) or {}
        registration_period = _select_registration_period_for_fees(fees)
        default_registration_type = _select_default_registration_type(fees, registration_period)
        default_pricing = calculate_conference_registration_pricing(
            user_id=user_id,
            conference_id=conference_id,
            fees=fees,
            registration_period=registration_period,
            registration_type=default_registration_type,
            workshop=False,
            banquet=False
        )
        default_amount = default_pricing['total_amount']

        user_profile = db.reference(f'users/{user_id}').get() or {}
        authors = paper_data.get('authors') or []
        primary_author = authors[0] if authors else {}

        full_name = (
            user_profile.get('full_name')
            or primary_author.get('name')
            or (paper_data.get('user_email') or '').split('@')[0]
            or 'Participant'
        )
        email = paper_data.get('user_email') or user_profile.get('email') or ''
        phone = user_profile.get('phone') or ''
        institution = user_profile.get('institution') or primary_author.get('institution') or ''
        country = user_profile.get('country') or ''
        conference_name = conference.get('basic_info', {}).get('name', 'Conference')
        conference_code = conference.get('conference_code', '')

        registration_id, existing_registration = get_user_conference_registration(user_id, conference_id)
        created_new = False

        if existing_registration:
            payment_status = (existing_registration.get('payment_status') or 'pending').lower()
            registration_type = existing_registration.get('registration_type') or default_registration_type
            registration_period_value = (
                existing_registration.get('registration_period') or registration_period
            )
            workshop_selected = _as_bool(existing_registration.get('workshop', False))
            banquet_selected = _as_bool(existing_registration.get('banquet', False))
            registration_pricing = calculate_conference_registration_pricing(
                user_id=user_id,
                conference_id=conference_id,
                fees=fees,
                registration_period=registration_period_value,
                registration_type=registration_type,
                workshop=workshop_selected,
                banquet=banquet_selected
            )

            if payment_status == 'paid':
                total_amount = _safe_float(existing_registration.get('total_amount'), 0.0)
                if total_amount <= 0:
                    total_amount = registration_pricing['total_amount']
                extra_paper_count = int(existing_registration.get('extra_paper_count') or 0)
                extra_paper_fee_per_item = _safe_float(
                    existing_registration.get('extra_paper_fee_per_item'),
                    EXTRA_PAPER_FEE_USD
                )
                extra_paper_fee_total = _safe_float(
                    existing_registration.get('extra_paper_fee_total'),
                    extra_paper_count * extra_paper_fee_per_item
                )
            else:
                total_amount = registration_pricing['total_amount']
                extra_paper_count = registration_pricing['extra_paper_count']
                extra_paper_fee_per_item = registration_pricing['extra_paper_fee_per_item']
                extra_paper_fee_total = registration_pricing['extra_paper_fee_total']

            registration_update = {
                'full_name': existing_registration.get('full_name') or full_name,
                'email': existing_registration.get('email') or email,
                'phone': existing_registration.get('phone') or phone,
                'conference_name': existing_registration.get('conference_name') or conference_name,
                'conference_code': existing_registration.get('conference_code') or conference_code,
                'registration_type': registration_type,
                'registration_period': registration_period_value,
                'institution': existing_registration.get('institution') or institution,
                'country': existing_registration.get('country') or country,
                'total_amount': total_amount,
                'extra_paper': extra_paper_count > 0,
                'extra_paper_count': extra_paper_count,
                'extra_paper_fee_per_item': extra_paper_fee_per_item,
                'extra_paper_fee_total': extra_paper_fee_total,
                'paper_submission_id': paper_id,
                'paper_status': 'accepted',
                'payment_unlocked': True,
                'payment_unlocked_at': existing_registration.get('payment_unlocked_at') or now_iso,
                'updated_at': now_iso
            }

            if payment_status == 'paid':
                registration_update['workflow_status'] = 'paid'
            elif payment_status == 'payment_initiated':
                registration_update['workflow_status'] = 'payment_initiated'
            else:
                registration_update['workflow_status'] = 'paper_accepted_payment_unlocked'

            db.reference(f'registrations/{registration_id}').update(registration_update)
        else:
            registration_payload = {
                'user_id': user_id,
                'full_name': full_name,
                'email': email,
                'phone': phone,
                'conference_id': conference_id,
                'conference_code': conference_code,
                'conference_name': conference_name,
                'registration_type': default_registration_type,
                'registration_period': registration_period,
                'institution': institution,
                'country': country,
                'total_amount': default_amount,
                'extra_paper': default_pricing['extra_paper_count'] > 0,
                'extra_paper_count': default_pricing['extra_paper_count'],
                'extra_paper_fee_per_item': default_pricing['extra_paper_fee_per_item'],
                'extra_paper_fee_total': default_pricing['extra_paper_fee_total'],
                'workshop': False,
                'banquet': False,
                'payment_status': 'pending',
                'payment_method': '',
                'payment_unlocked': True,
                'payment_unlocked_at': now_iso,
                'paper_status': 'accepted',
                'paper_submission_id': paper_id,
                'workflow_status': 'paper_accepted_payment_unlocked',
                'submission_date': now_iso,
                'created_at': now_iso,
                'updated_at': now_iso,
                'auto_created_from_paper': True
            }
            new_registration_ref = db.reference('registrations').push(registration_payload)
            registration_id = new_registration_ref.key
            created_new = True

        registration = db.reference(f'registrations/{registration_id}').get() or {}

        db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}').update({
            'registration_id': registration_id,
            'updated_at': now_iso
        })

        upsert_user_conference_submission_index(user_id, conference_id, paper_id, {
            'conference_id': conference_id,
            'paper_id': paper_id,
            'registration_id': registration_id,
            'paper_title': paper_data.get('paper_title', 'Untitled Paper'),
            'conference_name': conference_name,
            'status': 'accepted',
            'is_deleted': False,
            'submitted_at': paper_data.get('submitted_at', now_iso),
            'updated_at': now_iso
        })

        user_registrations_ref = db.reference(f'user_registrations/{user_id}')
        existing_user_regs = user_registrations_ref.get() or {}
        already_indexed = any(
            reg and reg.get('registration_id') == registration_id
            for reg in existing_user_regs.values()
        )

        if not already_indexed:
            user_registrations_ref.push({
                'conference_id': conference_id,
                'registration_id': registration_id,
                'conference_name': conference_name,
                'status': (registration.get('payment_status') or 'pending'),
                'created_at': now_iso
            })

        return registration_id, registration, created_new
    except Exception as e:
        print(f"Error ensuring conference registration for accepted paper: {e}")
        return None, None, False

def _parse_human_date(value):
    """Convert ISO/date strings to a human-readable date."""
    if not value:
        return ''
    text = str(value)
    date_only = text.split('T')[0].split(' ')[0]
    parsed = None
    for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%m/%d/%Y'):
        try:
            parsed = datetime.strptime(date_only, fmt)
            break
        except Exception:
            continue
    if not parsed:
        try:
            parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except Exception:
            return text
    return parsed.strftime('%d %b %Y')

def _load_letter_font(size, bold=False):
    """Load a truetype font for PDF rendering with safe fallbacks."""
    candidates = [
        (
            '/System/Library/Fonts/Supplemental/Arial Bold.ttf',
            '/System/Library/Fonts/Supplemental/Arial.ttf'
        ),
        (
            '/Library/Fonts/Arial Bold.ttf',
            '/Library/Fonts/Arial.ttf'
        ),
        (
            '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
            '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'
        )
    ]

    for bold_path, regular_path in candidates:
        path = bold_path if bold else regular_path
        try:
            return ImageFont.truetype(path, size=size)
        except Exception:
            continue
    return ImageFont.load_default()

def _draw_wrapped_text(draw, text, x, y, font, fill, max_width, line_spacing=6):
    """Draw wrapped text and return the next y position."""
    if not text:
        return y
    lines = []
    for paragraph in str(text).split('\n'):
        paragraph = paragraph.strip()
        if not paragraph:
            lines.append('')
            continue
        words = paragraph.split()
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            bbox = draw.textbbox((0, 0), candidate, font=font)
            if (bbox[2] - bbox[0]) <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)

    for line in lines:
        draw.text((x, y), line, font=font, fill=fill)
        bbox = draw.textbbox((x, y), line if line else 'Ag', font=font)
        y += (bbox[3] - bbox[1]) + line_spacing
    return y


def _load_letter_stamp(target_width=220):
    """Load the official GIIR stamp from Firebase Storage for PDF letters."""
    bucket_candidates = []
    configured_bucket = ((app.config.get('FIREBASE_CONFIG') or {}).get('storageBucket') or '').strip()
    env_bucket = (os.environ.get('FIREBASE_STORAGE_BUCKET') or '').strip()
    project_id = (
        (os.environ.get('FIREBASE_PROJECT_ID') or '').strip()
        or ((app.config.get('FIREBASE_CONFIG') or {}).get('projectId') or '').strip()
    )

    if configured_bucket:
        bucket_candidates.append(configured_bucket)
    if env_bucket and env_bucket not in bucket_candidates:
        bucket_candidates.append(env_bucket)
    if project_id:
        for derived in (f"{project_id}.firebasestorage.app", f"{project_id}.appspot.com"):
            if derived not in bucket_candidates:
                bucket_candidates.append(derived)
    if 'giir-66ae6.firebasestorage.app' not in bucket_candidates:
        bucket_candidates.append('giir-66ae6.firebasestorage.app')

    stamp_paths = []
    env_stamp_path = (os.environ.get('LETTER_STAMP_PATH') or '').strip()
    if env_stamp_path:
        stamp_paths.append(env_stamp_path)
    for path in ('stamp/GIIR_STAMP.png', 'stamp/giir_stamp.png', 'stamps/GIIR_STAMP.png'):
        if path not in stamp_paths:
            stamp_paths.append(path)

    attempted = []
    for bucket_name in bucket_candidates:
        for stamp_path in stamp_paths:
            attempted.append(f"{bucket_name}/{stamp_path}")
            try:
                bucket = storage.bucket(bucket_name)
                blob = bucket.blob(stamp_path)
                if not blob.exists():
                    continue

                stamp_bytes = blob.download_as_bytes()
                if not stamp_bytes:
                    print(f"[PDF] Empty stamp file at {bucket_name}/{stamp_path}")
                    continue

                stamp = Image.open(io.BytesIO(stamp_bytes))
                stamp.load()
                stamp = stamp.convert('RGBA')
                if target_width and stamp.width > 0:
                    aspect_ratio = stamp.height / stamp.width
                    target_height = max(1, int(target_width * aspect_ratio))
                    stamp = stamp.resize((target_width, target_height), Image.LANCZOS)

                print(f"[PDF] Loaded GIIR stamp from {bucket_name}/{stamp_path}")
                return stamp
            except Exception as stamp_err:
                print(f"[PDF] Stamp load failed for {bucket_name}/{stamp_path}: {stamp_err}")

    print(f"[PDF] Could not load GIIR stamp. Tried: {', '.join(attempted)}")
    return None


def _draw_letter_stamp(image, width, height, margin, stamp_target_width=220):
    """Place the GIIR stamp near the bottom-right of the letter."""
    stamp = _load_letter_stamp(target_width=stamp_target_width)
    if not stamp:
        return False

    stamp_x = width - margin - stamp.width
    stamp_y = height - margin - stamp.height
    image.paste(stamp, (stamp_x, stamp_y), stamp)
    return True


def _get_acceptance_letter_bank_details():
    """International bank transfer details used in acceptance communications."""
    return [
        ("Beneficiary Name", "Global Institute on Innovative Research"),
        ("Bank Name", "First National Bank (FNB)"),
        ("Branch Name", "My Branch"),
        ("Account Number", "63141579186"),
        ("Branch Code", "255355"),
        ("SWIFT Code", "FIRNZAJJ"),
        (
            "Bank Address",
            "First National Bank, a division of FirstRand Bank Limited, South Africa"
        ),
    ]

def generate_acceptance_letter_pdf(paper_data, conference_data, registration_data=None, comments=''):
    """Generate a branded acceptance letter PDF as bytes."""
    width, height = 1240, 1754  # A4-ish at high readability
    image = Image.new('RGB', (width, height), '#ffffff')
    draw = ImageDraw.Draw(image)

    navy = '#123e7a'
    deep_blue = '#0f2f62'
    red = '#d01616'
    gold = '#f0b400'
    text_dark = '#10243f'
    text_muted = '#334e68'

    font_title = _load_letter_font(44, bold=True)
    font_h2 = _load_letter_font(28, bold=True)
    font_body = _load_letter_font(22, bold=False)
    font_body_bold = _load_letter_font(22, bold=True)
    font_small = _load_letter_font(18, bold=False)
    font_label = _load_letter_font(20, bold=True)

    conference_basic = (conference_data or {}).get('basic_info', {}) or {}
    conference_name = conference_basic.get('name', 'Global Conferences')
    conference_id = (conference_data or {}).get('conference_id') or paper_data.get('conference_id') or ''
    location = conference_basic.get('location', 'Conference Venue')
    start_date = _parse_human_date(conference_basic.get('start_date') or conference_basic.get('date') or '')
    end_date = _parse_human_date(conference_basic.get('end_date') or '')
    conference_code = (
        (registration_data or {}).get('conference_code')
        or (conference_data or {}).get('conference_code')
        or ''
    )

    authors = paper_data.get('authors') or []
    primary_author = authors[0].get('name') if authors else 'Author'
    co_authors = ', '.join(a.get('name') for a in authors[1:] if a.get('name')) if len(authors) > 1 else 'None'

    paper_title = paper_data.get('paper_title', 'Untitled Paper')
    paper_id = paper_data.get('paper_id') or 'N/A'
    acceptance_date = _parse_human_date(paper_data.get('updated_at') or datetime.now().isoformat())
    presentation_type = (paper_data.get('presentation_type') or 'Oral').replace('_', ' ').title()

    total_amount = _safe_float((registration_data or {}).get('total_amount'), 0.0)
    payment_link = f"{app.config.get('CONFERENCE_URL', '').rstrip('/')}/conferences/{conference_id}/register" if conference_id else f"{app.config.get('CONFERENCE_URL', '').rstrip('/')}/dashboard"
    if not app.config.get('CONFERENCE_URL'):
        payment_link = f"/conferences/{conference_id}/register" if conference_id else "/dashboard"

    registration_deadline = _parse_human_date(conference_basic.get('start_date') or '') or 'Before conference start date'

    y = 70
    margin = 70
    content_width = width - (margin * 2)

    # ── Header: logo + conference info ────────────────────────────────────────
    logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'images', 'giirlogo.jpg')
    logo_h = 110  # target logo height in PDF pixels
    text_x = margin  # default: text starts at left margin
    try:
        logo_img = Image.open(logo_path).convert('RGBA')
        aspect = logo_img.width / logo_img.height
        logo_w = int(logo_h * aspect)
        logo_img = logo_img.resize((logo_w, logo_h), Image.LANCZOS)
        # Paste logo at top-left
        image.paste(logo_img, (margin, y), logo_img)
        text_x = margin + logo_w + 20  # text starts after the logo
    except Exception as _logo_err:
        print(f"[PDF] Could not load GIIR logo: {_logo_err}")
        draw.text((margin, y), "GIIR", font=font_title, fill=red)
        text_x = margin + 150

    # Draw org name beside the logo (vertically centred within logo height)
    org_text = "Global Institute on Innovative Research"
    org_bbox = draw.textbbox((0, 0), org_text, font=font_h2)
    org_h = org_bbox[3] - org_bbox[1]
    org_y = y + max(0, (logo_h - org_h) // 2)
    draw.text((text_x, org_y), org_text, font=font_h2, fill=navy)

    # Move below the logo row
    y += logo_h + 16

    # Conference name on its own NEW line, wrapped if long
    y = _draw_wrapped_text(draw, conference_name, margin, y, font_h2, deep_blue, content_width, line_spacing=6)
    y += 10

    date_line = f"{location}"
    if start_date and end_date:
        date_line = f"{location} | {start_date} - {end_date}"
    elif start_date:
        date_line = f"{location} | {start_date}"
    draw.text((margin, y), date_line, font=font_small, fill=text_muted)

    y += 52
    draw.rectangle([margin, y, width - margin, y + 48], fill=deep_blue)
    draw.text((margin + 20, y + 10), "PAPER ACCEPTANCE LETTER", font=font_h2, fill='#ffffff')
    y += 72

    # Intro
    draw.text((margin, y), f"Dear {primary_author},", font=font_body_bold, fill=text_dark)
    y += 44
    intro = (
        f"Congratulations! We are pleased to confirm that your paper has been accepted for presentation at {conference_name}. "
        f"Presentation type: {presentation_type}. To secure your participation, please complete your registration and payment before the deadline."
    )
    y = _draw_wrapped_text(draw, intro, margin, y, font_body, text_dark, content_width, line_spacing=8)
    y += 14

    # Key details rows
    def detail_row(label, value, current_y):
        label_width = 240
        row_h = 46
        draw.rectangle([margin, current_y, margin + label_width, current_y + row_h], fill=red)
        draw.text((margin + 10, current_y + 10), label, font=font_label, fill='#ffffff')
        draw.rectangle([margin + label_width, current_y, width - margin, current_y + row_h], outline='#d6dde7', width=2)
        draw.text((margin + label_width + 12, current_y + 10), str(value), font=font_body_bold, fill=text_dark)
        return current_y + row_h + 8

    y = detail_row("Paper Title:", paper_title, y)
    y = detail_row("Author(s):", primary_author, y)
    y = detail_row("Co-author(s):", co_authors, y)
    y = detail_row("Paper ID:", paper_id, y)
    y = detail_row("Conference Code:", conference_code or 'N/A', y)
    y = detail_row("Acceptance Date:", acceptance_date, y)

    y += 10
    draw.text((margin, y), "Complete registration and payment using one of the options below:", font=font_body_bold, fill=navy)
    y += 42

    # Options
    draw.rectangle([margin, y, width - margin, y + 38], fill=deep_blue)
    draw.text((margin + 12, y + 8), "Option 1: Online Payment", font=font_label, fill='#ffffff')
    y += 38
    link_box_top = y  # remember for PDF hyperlink annotation
    draw.rectangle([margin, y, width - margin, y + 58], outline='#cdd7e3', width=2)
    # Draw payment link text in a clearly-clickable style
    draw.text((margin + 12, y + 16), payment_link, font=font_body_bold, fill='#1a56a8')
    link_box_bottom = y + 58
    y += 76

    draw.rectangle([margin, y, width - margin, y + 38], fill=gold)
    draw.text((margin + 12, y + 8), "Option 2: Offline Payment (Bank Transfer)", font=font_label, fill=text_dark)
    y += 38
    option2_top = y
    option2_height = 250
    draw.rectangle([margin, option2_top, width - margin, option2_top + option2_height], outline='#cdd7e3', width=2)
    bank_detail_lines = [
        f"{label}: {value}"
        for label, value in _get_acceptance_letter_bank_details()
    ]
    offline_text = "\n".join(bank_detail_lines)
    _draw_wrapped_text(
        draw,
        offline_text,
        margin + 12,
        option2_top + 12,
        font_small,
        text_dark,
        content_width - 24,
        line_spacing=5
    )
    y = option2_top + option2_height + 18

    # Notes
    notes_y = y
    notes = [
        "After payment, send proof of payment to conference admin: admin@globalconferences.co.za.",
        "Registration fee is non-refundable once processed.",
        "Travel, visa, and accommodation arrangements are the responsibility of the author."
    ]
    for note in notes:
        draw.text((margin, notes_y), f"- {note}", font=font_small, fill=red)
        notes_y += 28
    y = notes_y + 8

    # Deadline box
    draw.rectangle([margin, y, width - margin, y + 60], fill='#e6eff8', outline='#8fa8c5', width=2)
    draw.text((margin + 14, y + 16), "Last date for registration/payment:", font=font_body_bold, fill=navy)
    draw.text((margin + 520, y + 16), registration_deadline, font=font_body_bold, fill=text_dark)
    y += 80

    if comments:
        draw.text((margin, y), "Reviewer Notes:", font=font_body_bold, fill=text_dark)
        y += 32
        y = _draw_wrapped_text(draw, comments, margin, y, font_small, text_muted, content_width, line_spacing=6)
        y += 10

    footer = (
        "Kindly confirm your registration before the deadline.\n"
        "Global Conferences Admin"
    )
    _draw_wrapped_text(draw, footer, margin, y, font_small, text_dark, content_width, line_spacing=6)
    _draw_letter_stamp(image, width, height, margin, stamp_target_width=220)

    # ── Save as PDF via Pillow (image layer) ──────────────────────────────────
    img_pdf_buffer = io.BytesIO()
    image.save(img_pdf_buffer, format='PDF', resolution=150.0)
    img_pdf_bytes = img_pdf_buffer.getvalue()

    # ── Overlay a clickable hyperlink annotation using ReportLab ──────────────
    try:
        # Optional deps (see requirements.txt); analyzer may not see venv/stubs.
        from reportlab.lib.pagesizes import A4  # pyright: ignore[reportMissingImports, reportMissingModuleSource]
        from reportlab.platypus import SimpleDocTemplate  # pyright: ignore[reportMissingImports, reportMissingModuleSource]
        from reportlab.lib.utils import ImageReader  # pyright: ignore[reportMissingImports, reportMissingModuleSource]
        from reportlab.pdfgen import canvas as rl_canvas  # pyright: ignore[reportMissingImports, reportMissingModuleSource]
        import pypdf  # pyright: ignore[reportMissingImports, reportMissingModuleSource]

        # Build a transparent ReportLab overlay PDF with just the link annotation
        overlay_buf = io.BytesIO()
        # A4 in points: 595.27 x 841.89 pt
        # Our image is 1240 x 1754 px @ 150 dpi → in pt: (1240/150)*72 ≈ 594.6 x (1754/150)*72 ≈ 841.9
        page_w_pt = (width / 150.0) * 72.0
        page_h_pt = (height / 150.0) * 72.0
        c = rl_canvas.Canvas(overlay_buf, pagesize=(page_w_pt, page_h_pt))

        # Convert pixel coords → PDF points (PDF origin is bottom-left)
        def px_to_pt_x(px):
            return (px / 150.0) * 72.0

        def px_to_pt_y(px_from_top):
            return page_h_pt - (px_from_top / 150.0) * 72.0

        link_x1 = px_to_pt_x(margin)
        link_y1 = px_to_pt_y(link_box_bottom)   # bottom of box in PDF coords
        link_x2 = px_to_pt_x(width - margin)
        link_y2 = px_to_pt_y(link_box_top)      # top of box in PDF coords

        c.linkURL(payment_link, (link_x1, link_y1, link_x2, link_y2), relative=0)
        c.save()

        # Merge the image PDF with the overlay using pypdf
        overlay_buf.seek(0)
        img_pdf_buffer.seek(0)
        reader_img = pypdf.PdfReader(img_pdf_buffer)
        reader_overlay = pypdf.PdfReader(overlay_buf)
        writer = pypdf.PdfWriter()
        page = reader_img.pages[0]
        page.merge_page(reader_overlay.pages[0])
        writer.add_page(page)
        final_buf = io.BytesIO()
        writer.write(final_buf)
        return final_buf.getvalue()

    except Exception as _pdf_link_err:
        print(f"[PDF] ReportLab/pypdf not available, returning image-only PDF: {_pdf_link_err}")
        return img_pdf_bytes


def generate_rejection_letter_pdf(paper_data, conference_data=None, comments=''):
    """Generate a branded rejection letter PDF as bytes."""
    width, height = 1240, 1754
    image = Image.new('RGB', (width, height), '#ffffff')
    draw = ImageDraw.Draw(image)

    navy = '#123e7a'
    deep_blue = '#0f2f62'
    red = '#d01616'
    text_dark = '#10243f'
    text_muted = '#334e68'
    panel_bg = '#f8fafc'
    panel_border = '#d6dde7'

    font_title = _load_letter_font(44, bold=True)
    font_h2 = _load_letter_font(28, bold=True)
    font_body = _load_letter_font(22, bold=False)
    font_body_bold = _load_letter_font(22, bold=True)
    font_small = _load_letter_font(18, bold=False)
    font_label = _load_letter_font(20, bold=True)

    conference_basic = (conference_data or {}).get('basic_info', {}) or {}
    conference_name = (
        conference_basic.get('name')
        or paper_data.get('conference_name')
        or 'Global Conferences'
    )
    location = conference_basic.get('location', '')
    start_date = _parse_human_date(conference_basic.get('start_date') or conference_basic.get('date') or '')
    end_date = _parse_human_date(conference_basic.get('end_date') or '')

    authors = paper_data.get('authors') or []
    primary_author = authors[0].get('name') if authors else 'Author'
    co_authors = ', '.join(a.get('name') for a in authors[1:] if a.get('name')) if len(authors) > 1 else 'None'

    paper_title = paper_data.get('paper_title', 'Untitled Paper')
    paper_id = paper_data.get('paper_id') or 'N/A'
    decision_date = _parse_human_date(paper_data.get('updated_at') or datetime.now().isoformat())
    presentation_type = (paper_data.get('presentation_type') or 'Oral').replace('_', ' ').title()

    y = 70
    margin = 70
    content_width = width - (margin * 2)

    logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'images', 'giirlogo.jpg')
    logo_h = 110
    text_x = margin
    try:
        logo_img = Image.open(logo_path).convert('RGBA')
        aspect = logo_img.width / logo_img.height
        logo_w = int(logo_h * aspect)
        logo_img = logo_img.resize((logo_w, logo_h), Image.LANCZOS)
        image.paste(logo_img, (margin, y), logo_img)
        text_x = margin + logo_w + 20
    except Exception as _logo_err:
        print(f"[PDF] Could not load GIIR logo: {_logo_err}")
        draw.text((margin, y), "GIIR", font=font_title, fill=red)
        text_x = margin + 150

    org_text = "Global Institute on Innovative Research"
    org_bbox = draw.textbbox((0, 0), org_text, font=font_h2)
    org_h = org_bbox[3] - org_bbox[1]
    org_y = y + max(0, (logo_h - org_h) // 2)
    draw.text((text_x, org_y), org_text, font=font_h2, fill=navy)

    y += logo_h + 16
    y = _draw_wrapped_text(draw, conference_name, margin, y, font_h2, deep_blue, content_width, line_spacing=6)
    y += 10

    date_line = location
    if start_date and end_date:
        date_line = f"{location} | {start_date} - {end_date}" if location else f"{start_date} - {end_date}"
    elif start_date:
        date_line = f"{location} | {start_date}" if location else start_date
    if date_line:
        draw.text((margin, y), date_line, font=font_small, fill=text_muted)
        y += 52
    else:
        y += 28

    draw.rectangle([margin, y, width - margin, y + 48], fill=deep_blue)
    draw.text((margin + 20, y + 10), "PAPER REJECTION LETTER", font=font_h2, fill='#ffffff')
    y += 72

    draw.text((margin, y), f"Dear {primary_author},", font=font_body_bold, fill=text_dark)
    y += 44
    intro = (
        f"Thank you for submitting your paper to {conference_name}. "
        "After review by the committee, we regret to inform you that the submission was not accepted for presentation."
    )
    y = _draw_wrapped_text(draw, intro, margin, y, font_body, text_dark, content_width, line_spacing=8)
    y += 18

    def detail_row(label, value, current_y):
        label_width = 240
        row_h = 46
        draw.rectangle([margin, current_y, margin + label_width, current_y + row_h], fill=red)
        draw.text((margin + 10, current_y + 10), label, font=font_label, fill='#ffffff')
        draw.rectangle([margin + label_width, current_y, width - margin, current_y + row_h], outline=panel_border, width=2)
        draw.text((margin + label_width + 12, current_y + 10), str(value), font=font_body_bold, fill=text_dark)
        return current_y + row_h + 8

    y = detail_row("Paper Title:", paper_title, y)
    y = detail_row("Author(s):", primary_author, y)
    y = detail_row("Co-author(s):", co_authors, y)
    y = detail_row("Paper ID:", paper_id, y)
    y = detail_row("Presentation Type:", presentation_type, y)
    y = detail_row("Decision Date:", decision_date, y)
    y += 18

    draw.text((margin, y), "Review Outcome", font=font_body_bold, fill=navy)
    y += 36
    outcome_top = y
    outcome_height = 120
    draw.rectangle([margin, outcome_top, width - margin, outcome_top + outcome_height], fill=panel_bg, outline=panel_border, width=2)
    outcome_text = (
        "This decision reflects the outcome of the current review round. "
        "We appreciate the time and effort invested in your submission."
    )
    _draw_wrapped_text(draw, outcome_text, margin + 18, outcome_top + 16, font_body, text_dark, content_width - 36, line_spacing=8)
    y = outcome_top + outcome_height + 24

    draw.text((margin, y), "Reviewer Comments", font=font_body_bold, fill=navy)
    y += 36
    comments_top = y
    comments_height = 300
    draw.rectangle([margin, comments_top, width - margin, comments_top + comments_height], fill=panel_bg, outline=panel_border, width=2)
    comments_text = comments or 'No additional comments were provided.'
    _draw_wrapped_text(draw, comments_text, margin + 18, comments_top + 16, font_body, text_muted, content_width - 36, line_spacing=8)
    y = comments_top + comments_height + 26

    closing = (
        "We encourage you to consider the reviewer feedback for future submissions.\n"
        "Thank you again for your interest in Global Conferences.\n\n"
        "Global Conferences Admin"
    )
    _draw_wrapped_text(draw, closing, margin, y, font_small, text_dark, content_width, line_spacing=6)
    _draw_letter_stamp(image, width, height, margin, stamp_target_width=220)

    pdf_buffer = io.BytesIO()
    image.save(pdf_buffer, format='PDF', resolution=150.0)
    return pdf_buffer.getvalue()

def send_acceptance_letter_email(paper_data, conference_data, registration_data=None, comments=''):
    """Send acceptance email with PDF attachment via Resend.
    
    Auto-enrolls the author into the conference registration when the paper is accepted.
    Falls back to fetching the author's email from their user profile if not embedded in paper_data.
    """
    try:
        conference_basic = (conference_data or {}).get('basic_info', {}) or {}
        conference_name = conference_basic.get('name', 'Conference')
        conference_id = (
            (conference_data or {}).get('conference_id')
            or paper_data.get('conference_id')
            or ''
        )
        conference_code = (conference_data or {}).get('conference_code') or ''
        paper_title = paper_data.get('paper_title', 'Untitled Paper')
        paper_id = paper_data.get('paper_id', 'paper')
        location = conference_basic.get('location', '')
        start_date = conference_basic.get('start_date') or conference_basic.get('date') or ''

        # ── Resolve recipient email ─────────────────────────────────────────────
        recipient = paper_data.get('user_email')
        if not recipient:
            user_id = paper_data.get('user_id')
            if user_id:
                try:
                    user_profile = db.reference(f'users/{user_id}').get() or {}
                    recipient = user_profile.get('email')
                except Exception:
                    pass
        if not recipient:
            print('[ACCEPTANCE EMAIL] No recipient email found — skipping send.')
            return False

        # ── Primary author name ─────────────────────────────────────────────────
        authors = paper_data.get('authors') or [{}]
        primary_author_name = authors[0].get('name', 'Author')
        presentation_type = (paper_data.get('presentation_type') or 'Oral').replace('_', ' ').title()

        # ── Payment / registration link ────────────────────────────────────────
        base_url = app.config.get('CONFERENCE_URL', '').rstrip('/')
        if base_url and conference_id:
            payment_link = f"{base_url}/conferences/{conference_id}/register"
        elif conference_id:
            payment_link = f"/conferences/{conference_id}/register"
        else:
            payment_link = f"{base_url}/dashboard" if base_url else '/dashboard'
        support_email = "admin@globalconferences.co.za"
        bank_details = _get_acceptance_letter_bank_details()
        bank_details_text = "\n".join(
            f"{label}: {value}"
            for label, value in bank_details
        )
        bank_details_html = "<br>".join(
            f"<strong>{label}:</strong> {value}"
            for label, value in bank_details
        )

        # ── Generate PDF ───────────────────────────────────────────────────────
        pdf_bytes = generate_acceptance_letter_pdf(
            paper_data=paper_data,
            conference_data=conference_data,
            registration_data=registration_data,
            comments=comments
        )

        # ── Plain-text body ────────────────────────────────────────────────────
        subject = f"Acceptance Letter - {conference_name}"
        body = f"""
Dear {primary_author_name},

Congratulations! We are delighted to inform you that your paper has been accepted for presentation at {conference_name}.

You have also been automatically enrolled in the conference.

Submission Details
------------------
Paper Title      : {paper_title}
Paper ID         : {paper_id}
Presentation Type: {presentation_type}
Conference       : {conference_name}{f" ({conference_code})" if conference_code else ''}
{f"Location         : {location}" if location else ''}
{f"Date             : {start_date}" if start_date else ''}

Next Steps
----------
Please complete your conference registration and payment using one of the options below:

Option 1: Online Payment
{payment_link}

Option 2: International Bank Transfer
{bank_details_text}
After transfer, send your proof of payment to: {support_email}

Your acceptance letter is attached as a PDF - please keep it for your records.

We look forward to welcoming you to {conference_name}!

Warm regards,
Global Conferences Admin
globalconferences.co.za
""".strip()

        # ── Rich HTML body ─────────────────────────────────────────────────────
        location_row = f'<tr><td style="padding:8px 12px;color:#64748b;font-size:13px;border-bottom:1px solid #f1f5f9;">Location</td><td style="padding:8px 12px;font-weight:600;font-size:13px;border-bottom:1px solid #f1f5f9;">{location}</td></tr>' if location else ''
        date_row = f'<tr><td style="padding:8px 12px;color:#64748b;font-size:13px;">Date</td><td style="padding:8px 12px;font-weight:600;font-size:13px;">{start_date}</td></tr>' if start_date else ''
        comments_block = f'''
        <div style="margin:24px 0;padding:16px 20px;background:#fffbeb;border-left:4px solid #f59e0b;border-radius:6px;">
          <p style="margin:0 0 4px;font-weight:700;color:#92400e;font-size:13px;">Reviewer Notes</p>
          <p style="margin:0;color:#78350f;font-size:13px;line-height:1.6;">{comments}</p>
        </div>''' if comments else ''

        # ── Logo via hosted URL (base64 bloats email past Gmail 102KB clip limit) ──
        _base_url = app.config.get('CONFERENCE_URL', 'https://globalconferences.co.za').rstrip('/')
        _logo_url = f"{_base_url}/static/images/giirlogo.jpg"
        _logo_tag = f'<img src="{_logo_url}" alt="Global Conferences" height="60" style="display:block;height:60px;width:auto;border:0;">'

        html = f"""
<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Paper Accepted – {conference_name}</title></head>
<body style="margin:0;padding:0;background:#f0f4f8;font-family:'Helvetica Neue',Helvetica,Arial,sans-serif;">

  <!-- Wrapper -->
  <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f0f4f8;padding:40px 0;">
    <tr><td align="center">

      <!-- Card -->
      <table width="600" cellpadding="0" cellspacing="0" border="0" style="background:#ffffff;border-radius:16px;overflow:hidden;box-shadow:0 4px 24px rgba(0,0,0,.10);">

        <!-- Header banner -->
        <tr>
          <td style="background:linear-gradient(135deg,#0f2f62 0%,#123e7a 60%,#1a56a8 100%);padding:32px 40px;">
            <table width="100%" cellpadding="0" cellspacing="0" border="0">
              <tr>
                <td style="vertical-align:middle;">
                  {_logo_tag}
                  <p style="margin:10px 0 0;font-size:12px;color:#93c5fd;letter-spacing:1px;text-transform:uppercase;">Global Institute on Innovative Research</p>
                </td>
                <td align="right" style="vertical-align:middle;">
                  <span style="display:inline-block;background:#d01616;color:#fff;font-size:11px;font-weight:700;letter-spacing:1px;padding:6px 14px;border-radius:20px;text-transform:uppercase;">Accepted</span>
                </td>
              </tr>
            </table>
          </td>
        </tr>

        <!-- Congratulations band -->
        <tr>
          <td style="background:#d01616;padding:14px 40px;">
            <p style="margin:0;font-size:15px;font-weight:700;color:#ffffff;letter-spacing:.5px;">
              &#127881; Congratulations — Your Paper Has Been Accepted!
            </p>
          </td>
        </tr>

        <!-- Body -->
        <tr>
          <td style="padding:36px 40px 0;">
            <p style="margin:0 0 20px;font-size:16px;color:#10243f;line-height:1.6;">Dear <strong>{primary_author_name}</strong>,</p>
            <p style="margin:0 0 20px;font-size:15px;color:#334e68;line-height:1.7;">
              We are thrilled to inform you that your paper has been <strong style="color:#0f2f62;">accepted for presentation</strong> at
              <strong>{conference_name}</strong>. You have also been <strong>automatically enrolled</strong> in the conference.
            </p>
            <p style="margin:0 0 28px;font-size:15px;color:#334e68;line-height:1.7;">
              Please find your official acceptance letter attached as a PDF — keep it for your records and any visa or travel arrangements.
            </p>
          </td>
        </tr>

        <!-- Submission details table -->
        <tr>
          <td style="padding:0 40px;">
            <p style="margin:0 0 12px;font-size:13px;font-weight:700;color:#0f2f62;text-transform:uppercase;letter-spacing:1px;">Submission Details</p>
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;">
              <tr style="background:#f8fafc;">
                <td style="padding:8px 12px;color:#64748b;font-size:13px;border-bottom:1px solid #f1f5f9;">Paper Title</td>
                <td style="padding:8px 12px;font-weight:600;font-size:13px;border-bottom:1px solid #f1f5f9;">{paper_title}</td>
              </tr>
              <tr>
                <td style="padding:8px 12px;color:#64748b;font-size:13px;border-bottom:1px solid #f1f5f9;">Paper ID</td>
                <td style="padding:8px 12px;font-weight:600;font-size:13px;border-bottom:1px solid #f1f5f9;">{paper_id}</td>
              </tr>
              <tr style="background:#f8fafc;">
                <td style="padding:8px 12px;color:#64748b;font-size:13px;border-bottom:1px solid #f1f5f9;">Presentation Type</td>
                <td style="padding:8px 12px;font-weight:600;font-size:13px;border-bottom:1px solid #f1f5f9;">{presentation_type}</td>
              </tr>
              <tr>
                <td style="padding:8px 12px;color:#64748b;font-size:13px;border-bottom:1px solid #f1f5f9;">Conference</td>
                <td style="padding:8px 12px;font-weight:600;font-size:13px;border-bottom:1px solid #f1f5f9;">{conference_name}{' (' + conference_code + ')' if conference_code else ''}</td>
              </tr>
              {location_row}
              {date_row}
            </table>
          </td>
        </tr>

        {comments_block}

        <!-- CTA -->
        <tr>
          <td style="padding:32px 40px;">
            <p style="margin:0 0 16px;font-size:14px;font-weight:700;color:#0f2f62;">Next Steps</p>
            <p style="margin:0 0 20px;font-size:14px;color:#334e68;line-height:1.7;">
              To secure your place at the conference, please complete your <strong>registration and payment</strong> using one of the options below:
            </p>
            <table cellpadding="0" cellspacing="0" border="0">
              <tr>
                <td style="border-radius:8px;background:linear-gradient(135deg,#d01616,#b91c1c);">
                  <a href="{payment_link}" style="display:inline-block;padding:14px 32px;font-size:15px;font-weight:700;color:#ffffff;text-decoration:none;border-radius:8px;letter-spacing:.3px;">Complete Registration &amp; Payment &rarr;</a>
                </td>
              </tr>
            </table>
            <p style="margin:12px 0 0;font-size:12px;color:#94a3b8;">Or copy this link: <a href="{payment_link}" style="color:#123e7a;">{payment_link}</a></p>
            <div style="margin-top:20px;padding:16px 20px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;">
              <p style="margin:0 0 10px;font-size:13px;font-weight:700;color:#0f2f62;">Option 2: International Bank Transfer</p>
              <p style="margin:0;font-size:13px;color:#334e68;line-height:1.7;">
                {bank_details_html}
              </p>
              <p style="margin:10px 0 0;font-size:12px;color:#475569;">
                After transfer, send your proof of payment to
                <a href="mailto:{support_email}" style="color:#123e7a;">{support_email}</a>.
              </p>
            </div>
          </td>
        </tr>

        <!-- Info note -->
        <tr>
          <td style="padding:0 40px 32px;">
            <div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:10px;padding:16px 20px;">
              <p style="margin:0;font-size:13px;color:#1e40af;line-height:1.7;">
                &#8505;&nbsp; <strong>Important:</strong> Registration fees are non-refundable once processed.
                Travel, visa and accommodation arrangements remain the responsibility of the author.
                After bank transfer, send your proof of payment to <strong>{support_email}</strong>.
              </p>
            </div>
          </td>
        </tr>

        <!-- Footer -->
        <tr>
          <td style="background:#0f2f62;padding:28px 40px;border-radius:0 0 16px 16px;">
            <p style="margin:0 0 6px;font-size:14px;font-weight:700;color:#ffffff;">Global Conferences Admin</p>
            <p style="margin:0;font-size:12px;color:#93c5fd;">
              <a href="https://globalconferences.co.za" style="color:#93c5fd;text-decoration:none;">globalconferences.co.za</a>
              &nbsp;|&nbsp; noreply@globalconferences.co.za
            </p>
            <p style="margin:12px 0 0;font-size:11px;color:#475569;">This email was sent automatically when your paper status was updated. Please do not reply directly to this email.</p>
          </td>
        </tr>

      </table>
    </td></tr>
  </table>

</body>
</html>
"""

        attachment_name = f"Acceptance_Letter_{secure_filename(str(paper_id))}.pdf"
        print(f"[ACCEPTANCE EMAIL] Sending acceptance letter to {recipient} for paper {paper_id}")
        result = send_email(
            recipients=[recipient],
            subject=subject,
            body=body,
            attachments=[{
                'path': attachment_name,
                'data': pdf_bytes
            }],
            html=html
        )
        if result:
            print(f"[ACCEPTANCE EMAIL] ✓ Sent successfully to {recipient}")
        else:
            print(f"[ACCEPTANCE EMAIL] ✗ Failed to send to {recipient}")
        return result
    except Exception as e:
        print(f"[ACCEPTANCE EMAIL] Error: {e}")
        import traceback
        traceback.print_exc()
        return False


def _resolve_paper_recipient_email(paper_data):
    """Resolve the recipient email for paper decision letters."""
    recipient = paper_data.get('user_email')
    if recipient:
        return recipient

    user_id = paper_data.get('user_id')
    if not user_id:
        return None

    try:
        user_profile = db.reference(f'users/{user_id}').get() or {}
        return user_profile.get('email')
    except Exception:
        return None


def send_rejection_letter_email(paper_data, conference_data=None, comments=''):
    """Send rejection email with PDF attachment via Resend."""
    try:
        recipient = _resolve_paper_recipient_email(paper_data)
        if not recipient:
            print('[REJECTION EMAIL] No recipient email found — skipping send.')
            return False

        conference_basic = (conference_data or {}).get('basic_info', {}) or {}
        conference_name = (
            conference_basic.get('name')
            or paper_data.get('conference_name')
            or 'Global Conferences'
        )
        paper_title = paper_data.get('paper_title', 'Untitled Paper')
        paper_id = paper_data.get('paper_id', 'paper')
        presentation_type = (paper_data.get('presentation_type') or 'Oral').replace('_', ' ').title()
        authors = paper_data.get('authors') or [{}]
        primary_author_name = authors[0].get('name', 'Author')
        comments_resolved = comments if comments else 'No additional comments provided.'

        pdf_bytes = generate_rejection_letter_pdf(
            paper_data=paper_data,
            conference_data=conference_data,
            comments=comments_resolved
        )

        subject = f"Rejection Letter - {conference_name}"
        body = f"""
Dear {primary_author_name},

Thank you for submitting your paper to {conference_name}.

After review by the committee, we regret to inform you that your submission was not accepted for presentation.

Submission Details
------------------
Paper Title      : {paper_title}
Paper ID         : {paper_id}
Presentation Type: {presentation_type}
Conference       : {conference_name}

Reviewer Comments
-----------------
{comments_resolved}

Your official rejection letter is attached as a PDF for your records.

Warm regards,
Global Conferences Admin
globalconferences.co.za
""".strip()

        html = f"""
<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Paper Rejected - {conference_name}</title></head>
<body style="margin:0;padding:0;background:#f0f4f8;font-family:'Helvetica Neue',Helvetica,Arial,sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f0f4f8;padding:40px 0;">
    <tr><td align="center">
      <table width="600" cellpadding="0" cellspacing="0" border="0" style="background:#ffffff;border-radius:16px;overflow:hidden;box-shadow:0 4px 24px rgba(0,0,0,.10);">
        <tr>
          <td style="background:linear-gradient(135deg,#0f2f62 0%,#123e7a 60%,#1a56a8 100%);padding:32px 40px;">
            <p style="margin:0;font-size:12px;color:#93c5fd;letter-spacing:1px;text-transform:uppercase;">Global Institute on Innovative Research</p>
            <h1 style="margin:12px 0 0;font-size:26px;line-height:1.3;color:#ffffff;">Paper Review Decision</h1>
          </td>
        </tr>
        <tr>
          <td style="background:#d01616;padding:14px 40px;">
            <p style="margin:0;font-size:15px;font-weight:700;color:#ffffff;">Paper submission not accepted</p>
          </td>
        </tr>
        <tr>
          <td style="padding:36px 40px 0;">
            <p style="margin:0 0 20px;font-size:16px;color:#10243f;line-height:1.6;">Dear <strong>{primary_author_name}</strong>,</p>
            <p style="margin:0 0 20px;font-size:15px;color:#334e68;line-height:1.7;">
              Thank you for submitting your paper to <strong>{conference_name}</strong>. After review by the committee,
              we regret to inform you that this submission was not accepted for presentation.
            </p>
            <p style="margin:0 0 28px;font-size:15px;color:#334e68;line-height:1.7;">
              Your official rejection letter is attached as a PDF for your records.
            </p>
          </td>
        </tr>
        <tr>
          <td style="padding:0 40px;">
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;">
              <tr style="background:#f8fafc;">
                <td style="padding:8px 12px;color:#64748b;font-size:13px;border-bottom:1px solid #f1f5f9;">Paper Title</td>
                <td style="padding:8px 12px;font-weight:600;font-size:13px;border-bottom:1px solid #f1f5f9;">{paper_title}</td>
              </tr>
              <tr>
                <td style="padding:8px 12px;color:#64748b;font-size:13px;border-bottom:1px solid #f1f5f9;">Paper ID</td>
                <td style="padding:8px 12px;font-weight:600;font-size:13px;border-bottom:1px solid #f1f5f9;">{paper_id}</td>
              </tr>
              <tr style="background:#f8fafc;">
                <td style="padding:8px 12px;color:#64748b;font-size:13px;">Presentation Type</td>
                <td style="padding:8px 12px;font-weight:600;font-size:13px;">{presentation_type}</td>
              </tr>
            </table>
          </td>
        </tr>
        <tr>
          <td style="padding:24px 40px 32px;">
            <div style="padding:16px 20px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;">
              <p style="margin:0 0 8px;font-size:13px;font-weight:700;color:#0f2f62;">Reviewer Comments</p>
              <p style="margin:0;font-size:13px;color:#334e68;line-height:1.7;white-space:pre-wrap;">{comments_resolved}</p>
            </div>
          </td>
        </tr>
        <tr>
          <td style="background:#0f2f62;padding:28px 40px;border-radius:0 0 16px 16px;">
            <p style="margin:0 0 6px;font-size:14px;font-weight:700;color:#ffffff;">Global Conferences Admin</p>
            <p style="margin:0;font-size:12px;color:#93c5fd;">
              <a href="https://globalconferences.co.za" style="color:#93c5fd;text-decoration:none;">globalconferences.co.za</a>
              &nbsp;|&nbsp; noreply@globalconferences.co.za
            </p>
          </td>
        </tr>
      </table>
    </td></tr>
  </table>
</body>
</html>
""".strip()

        attachment_name = f"Rejection_Letter_{secure_filename(str(paper_id))}.pdf"
        print(f"[REJECTION EMAIL] Sending rejection letter to {recipient} for paper {paper_id}")
        result = send_email(
            recipients=[recipient],
            subject=subject,
            body=body,
            attachments=[{
                'path': attachment_name,
                'data': pdf_bytes
            }],
            html=html
        )
        if result:
            print(f"[REJECTION EMAIL] ✓ Sent successfully to {recipient}")
        else:
            print(f"[REJECTION EMAIL] ✗ Failed to send to {recipient}")
        return result
    except Exception as e:
        print(f"[REJECTION EMAIL] Error: {e}")
        import traceback
        traceback.print_exc()
        return False

@app.route('/conferences')
def conference_discover():
    """Conference discovery page - list all available conferences from Firebase"""
    try:
        conferences = get_all_conferences()
        
        # Normalize, compute status, and sort
        normalized_conferences = {}
        # Use South African Standard Time (UTC+02:00) for all comparisons
        sast_tz = pytz.timezone('Africa/Johannesburg')
        now = datetime.now(sast_tz)

        # Helper to parse to SAST aware datetimes
        def _parse_date(value):
            """Parse to timezone-aware datetime in SAST. If input has timezone, convert to SAST; otherwise assume SAST."""
            try:
                if not value:
                    return None
                text = str(value)
                dt = None
                try:
                    # Handle ISO strings, with or without timezone
                    dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
                except Exception:
                    # Fallback to common date-only format
                    dt = datetime.strptime(text, '%Y-%m-%d')
                if getattr(dt, 'tzinfo', None) is None:
                    # Assume SAST if tz is missing
                    dt = sast_tz.localize(dt)
                else:
                    # Convert any tz-aware datetime to SAST
                    dt = dt.astimezone(sast_tz)
                return dt
            except Exception:
                return None

        # Process conferences from Firebase /conferences tree (same source as admin panel)
        for conf_id, conf_data in (conferences or {}).items():
            if not conf_data:
                continue

            # Ensure basic_info/settings exist to avoid template undefineds
            basic = conf_data.get('basic_info', {}) or {}
            conf_data.setdefault('basic_info', basic)
            conf_data.setdefault('settings', conf_data.get('settings', {}) or {})
            start_raw = basic.get('start_date')
            end_raw = basic.get('end_date')

            # Parse dates safely (supports 'YYYY-MM-DD' or ISO8601)
            def _parse_date(value):
                """Parse to timezone-aware datetime in SAST. If input has timezone, convert to SAST; otherwise assume SAST."""
                try:
                    if not value:
                        return None
                    text = str(value)
                    dt = None
                    try:
                        # Handle ISO strings, with or without timezone
                        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
                    except Exception:
                        # Fallback to common date-only format
                        dt = datetime.strptime(text, '%Y-%m-%d')
                    if getattr(dt, 'tzinfo', None) is None:
                        # Assume SAST if tz is missing
                        dt = sast_tz.localize(dt)
                    else:
                        # Convert any tz-aware datetime to SAST
                        dt = dt.astimezone(sast_tz)
                    return dt
                except Exception:
                    return None

            start_dt = _parse_date(start_raw)
            end_dt = _parse_date(end_raw)

            # Get admin-provided status
            admin_status = (basic.get('status') or '').strip().lower()
            
            # Normalize common synonyms if admin provided a value
            synonym_map = {
                'future': 'upcoming',
                'scheduled': 'upcoming',
                'soon': 'upcoming',
                'open': 'active',
                'live': 'active',
                'closed': 'past',
                'ended': 'past',
                'finished': 'past'
            }
            if admin_status in synonym_map:
                admin_status = synonym_map[admin_status]

            # AUTO-COMPUTE status based on dates (prioritize date-based logic)
            # This ensures past conferences are always marked correctly even if admin forgot
            computed_status = None
            if start_dt and end_dt:
                # Date-based auto-detection
                if now > end_dt:
                    # Conference has ENDED - ALWAYS mark as past
                    computed_status = 'past'
                elif now < start_dt:
                    # Conference hasn't STARTED yet
                    # Allow admin to set as 'active' for early registration/submissions
                    if admin_status == 'active':
                        computed_status = 'active'
                    else:
                        computed_status = 'upcoming'
                else:
                    # Conference is ONGOING (start_dt <= now <= end_dt)
                    computed_status = 'active'
            elif end_dt and now > end_dt:
                # Only end date available, and it has passed
                computed_status = 'past'
            elif start_dt and now < start_dt:
                # Only start date available, and it hasn't started
                computed_status = 'upcoming'
            else:
                # No dates available or dates are invalid, use admin status
                computed_status = admin_status if admin_status else 'draft'

            # Inject back so templates can rely on basic_info.status
            conf_data['basic_info']['status'] = computed_status
            
            # Ensure registration isn't open for past conferences
            if computed_status == 'past':
                conf_data['settings']['registration_enabled'] = False
                conf_data['settings']['paper_submission_enabled'] = False
            
            # SKIP draft conferences on public discovery page (only show to admins)
            if computed_status == 'draft':
                continue

            normalized_conferences[conf_id] = conf_data

        # Optional: sort by start date ascending (upcoming first)
        def _sort_key(item):
            start_val = item[1].get('basic_info', {}).get('start_date')
            parsed = _parse_date(start_val)
            return parsed or now

        conferences_sorted = dict(sorted(normalized_conferences.items(), key=_sort_key))
        _, _papers_by_conf = _get_all_published_papers(include_admin_fields=False)
        published_paper_counts = {cid: len(plist) for cid, plist in _papers_by_conf.items() if plist}

        return render_template(
            'conferences/discover.html',
            conferences=conferences_sorted,
            published_paper_counts=published_paper_counts,
            site_design=get_site_design()
        )
    except Exception as e:
        print(f"Error loading conferences: {e}")
        flash('Error loading conferences.', 'error')
        return render_template('conferences/discover.html',
                             conferences={},
                             published_paper_counts={},
                             site_design=get_site_design())

@app.route('/conferences/<conference_id>')
def conference_details(conference_id):
    """Conference details page"""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            # Try resolving from Admin About Content synthetic entries
            conference = _get_about_content_conference(conference_id)
        if not conference:
            flash('Conference not found.', 'error')
            return redirect(url_for('conference_discover'))

        user_can_register = False
        user_submission_status = None
        if current_user.is_authenticated:
            _, existing_registration = get_user_conference_registration(current_user.id, conference_id)
            latest_submission_id, latest_submission = get_latest_user_conference_submission(
                current_user.id,
                conference_id
            )
            accepted_submission_id, accepted_submission = get_latest_accepted_conference_submission(
                current_user.id,
                conference_id
            )

            if existing_registration:
                user_can_register = True
                user_submission_status = (
                    existing_registration.get('paper_status')
                    or (latest_submission or {}).get('status')
                )
            else:
                # Allow delegates to register without submission; authors still need accepted submission
                # The registration type is selected on the form, so allow access for all types
                # Type-specific validation happens on form submission
                user_can_register = True  # Allow access to registration page for all types
                if latest_submission_id and latest_submission:
                    user_submission_status = latest_submission.get('status')

        published_papers = _get_published_papers_for_conference(conference_id, include_admin_fields=False)

        return render_template(
            'conferences/details.html',
            conference=conference,
            conference_id=conference_id,
            user_can_register=user_can_register,
            user_submission_status=(user_submission_status or '').lower(),
            conference_programme=resolve_conference_programme(conference),
            important_dates=resolve_conference_important_dates(conference),
            published_papers=published_papers,
            site_design=get_site_design(),
        )
    except Exception as e:
        print(f"Error loading conference details: {e}")
        flash('Error loading conference details.', 'error')
        return redirect(url_for('conference_discover'))

@app.route('/conferences/<conference_id>/register', methods=['GET', 'POST'])
@login_required
def conference_registration(conference_id):
    """Conference registration step (payment happens only after paper approval)."""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            flash('Conference not found.', 'error')
            return redirect(url_for('conference_discover'))

        registration_id, existing_registration = get_user_conference_registration(current_user.id, conference_id)
        edit_mode_requested = request.args.get('edit') == '1'
        show_edit_form = False
        latest_submission_id, latest_submission = get_latest_user_conference_submission(current_user.id, conference_id)
        accepted_submission_id, accepted_submission = get_latest_accepted_conference_submission(
            current_user.id,
            conference_id
        )
        has_accepted_submission = bool(accepted_submission_id and accepted_submission)

        if has_accepted_submission:
            needs_unlock_sync = (
                not existing_registration
                or not _as_bool((existing_registration or {}).get('payment_unlocked', False))
                or (existing_registration.get('paper_status') or '').lower() != 'accepted'
            )
            if needs_unlock_sync:
                ensured_registration_id, ensured_registration, _ = ensure_conference_registration_for_accepted_paper(
                    current_user.id,
                    conference_id,
                    accepted_submission_id,
                    accepted_submission
                )
                if ensured_registration_id and ensured_registration:
                    registration_id = ensured_registration_id
                    existing_registration = ensured_registration

        existing_payment_status = ((existing_registration or {}).get('payment_status') or '').lower()
        if existing_registration and edit_mode_requested:
            if existing_payment_status in ['paid', 'payment_initiated']:
                flash('Registration selections cannot be edited after payment has started.', 'info')
            else:
                show_edit_form = True
        # Auto-created registrations (from paper acceptance): show type selection form
        # so user can choose their registration type before paying.
        if (
            existing_registration
            and existing_payment_status not in ['paid', 'payment_initiated']
            and _as_bool((existing_registration or {}).get('auto_created_from_paper', False))
        ):
            show_edit_form = True
        registration_enabled = conference.get('settings', {}).get('registration_enabled', False)
        latest_paper_status = None
        if latest_submission:
            latest_paper_status = latest_submission.get('status')
        elif existing_registration:
            latest_paper_status = existing_registration.get('paper_status')

        # Allow existing registrants to complete submission/payment even after
        # admins close new registrations.
        # For new registrations, check will happen in POST with type-specific logic
        # (delegates can register even if new registrations are closed)
        registration_blocked_for_new = not registration_enabled and not existing_registration
        if registration_blocked_for_new and not has_accepted_submission:
            # Give users a chance to see the form and choose their type
            # They'll be properly blocked on POST if not allowed
            pass

        # Delegates don't need submitted papers, only authors do
        # For GET requests without existing registration and no accepted submission,
        # allow them to access the form so they can choose registration type
        # Type-specific validation happens on form submission (POST)
        if request.method == 'GET' and not existing_registration and not has_accepted_submission:
            # Don't block access here - let them choose their registration type
            # If they choose an author type on submission, they'll be prompted to submit
            pass  # Allow access to the form for all types

        if request.method == 'GET':
            fees = get_registration_fees(conference_id)
            current_period = get_current_registration_period()
            form_registration_period = (
                (existing_registration or {}).get('registration_period')
                or current_period
            )
            multi_submit_fee_info = get_multi_submit_fee_info(current_user.id, conference_id)

            if existing_registration and existing_payment_status != 'paid':
                existing_registration = sync_conference_registration_pricing(
                    registration_id=registration_id,
                    registration_data=existing_registration,
                    user_id=current_user.id,
                    conference_id=conference_id,
                    fees=fees
                )

            can_pay = bool(
                existing_registration
                and _as_bool(existing_registration.get('payment_unlocked', False))
                and ((existing_registration.get('payment_status') or '').lower() not in ['paid', 'payment_initiated'])
            )

            needs_type_confirmation = (
                show_edit_form
                and existing_registration
                and _as_bool((existing_registration or {}).get('auto_created_from_paper', False))
            )
            return render_template(
                'conferences/registration.html',
                conference=conference,
                conference_id=conference_id,
                fees=fees,
                current_period=current_period,
                existing_registration=existing_registration,
                existing_registration_id=registration_id,
                latest_paper_status=latest_paper_status,
                can_pay=can_pay,
                show_edit_form=show_edit_form,
                needs_type_confirmation=needs_type_confirmation,
                form_registration_period=form_registration_period,
                multi_submit_fee_info=multi_submit_fee_info,
                site_design=get_site_design()
            )

        if request.is_json:
            registration_data = request.get_json(silent=True) or {}
            reg_type = registration_data.get('registration_type', '').lower()
            
            if not registration_enabled and not existing_registration and not has_accepted_submission:
                return jsonify({
                    'success': False,
                    'error': 'Registration is not enabled for this conference.'
                }), 403

            # Delegates don't need accepted submissions, but authors do
            is_delegate_type = reg_type in ['physical_delegate', 'listener']
            if not existing_registration and not has_accepted_submission and not is_delegate_type:
                return jsonify({
                    'success': False,
                    'error': 'Registration as an author is available only after your paper is accepted. '
                             'Please submit your paper first and wait for admin approval, or register as a delegate instead.'
                }), 403

            required_fields = [
                'registration_type',
                'registration_period',
                'total_amount',
                'institution',
                'country'
            ]
            for field in required_fields:
                if not registration_data.get(field):
                    return jsonify({
                        'success': False,
                        'error': f'Missing required field: {field}'
                    }), 400

            if existing_registration and existing_payment_status == 'paid':
                return jsonify({
                    'success': False,
                    'error': 'This conference registration has already been paid.'
                }), 400
            if existing_registration and existing_payment_status == 'payment_initiated':
                return jsonify({
                    'success': False,
                    'error': 'Payment has already started for this registration. Please complete payment first.'
                }), 400

            fees = get_registration_fees(conference_id)
            if not fees:
                return jsonify({
                    'success': False,
                    'error': 'Registration fees not configured'
                }), 500

            period = registration_data['registration_period']
            reg_type = registration_data['registration_type']
            period_fees = (fees.get(period) or {}).get('fees') or {}
            if reg_type not in period_fees:
                return jsonify({
                    'success': False,
                    'error': 'Invalid registration type for selected fee period.'
                }), 400

            workshop_selected = _as_bool(registration_data.get('workshop', False))
            banquet_selected = _as_bool(registration_data.get('banquet', False))
            pricing = calculate_conference_registration_pricing(
                user_id=current_user.id,
                conference_id=conference_id,
                fees=fees,
                registration_period=period,
                registration_type=reg_type,
                workshop=workshop_selected,
                banquet=banquet_selected
            )
            expected_amount = pricing['total_amount']
            client_total = _safe_float(registration_data.get('total_amount'), -1.0)
            if client_total < 0:
                return jsonify({
                    'success': False,
                    'error': 'Invalid amount calculation'
                }), 400
            if abs(client_total - expected_amount) > 0.01:
                print(
                    f"[PRICING] Registration amount mismatch for user {current_user.id} conference {conference_id}. "
                    f"Client={client_total}, Server={expected_amount}. Using server value."
                )

            now_iso = datetime.now().isoformat()
            full_name = current_user.full_name or current_user.email.split('@')[0]
            existing_payment_unlocked = _as_bool((existing_registration or {}).get('payment_unlocked', False))
            # Delegates can pay immediately without paper acceptance; authors need accepted submission
            is_delegate_type = reg_type in ['physical_delegate', 'listener']
            payment_unlocked = existing_payment_unlocked or has_accepted_submission or is_delegate_type
            paper_status = (
                'accepted'
                if has_accepted_submission
                else (existing_registration or {}).get('paper_status', 'not_submitted')
            )
            workflow_status = (
                'paper_accepted_payment_unlocked'
                if payment_unlocked
                else (existing_registration or {}).get('workflow_status', 'registered')
            )
            registration_record = {
                'user_id': current_user.id,
                'full_name': full_name,
                'email': current_user.email,
                'phone': getattr(current_user, 'phone', ''),
                'conference_id': conference_id,
                'conference_code': conference.get('conference_code', ''),
                'conference_name': conference.get('basic_info', {}).get('name', 'Conference'),
                'registration_type': reg_type,
                'registration_period': period,
                'institution': registration_data.get('institution', '').strip(),
                'country': registration_data.get('country', '').strip(),
                'total_amount': expected_amount,
                'extra_paper': pricing['extra_paper_count'] > 0,
                'extra_paper_count': pricing['extra_paper_count'],
                'extra_paper_fee_per_item': pricing['extra_paper_fee_per_item'],
                'extra_paper_fee_total': pricing['extra_paper_fee_total'],
                'workshop': workshop_selected,
                'banquet': banquet_selected,
                'payment_status': (existing_registration or {}).get('payment_status', 'pending'),
                'payment_method': (existing_registration or {}).get('payment_method', ''),
                'payment_unlocked': payment_unlocked,
                'paper_status': paper_status,
                'workflow_status': workflow_status,
                'submission_date': (existing_registration or {}).get('submission_date', now_iso),
                'created_at': (existing_registration or {}).get('created_at', now_iso),
                'updated_at': now_iso
            }

            if payment_unlocked and not (existing_registration or {}).get('payment_unlocked_at'):
                registration_record['payment_unlocked_at'] = now_iso

            # User confirmed their registration type; clear auto-created flag so they
            # see the workflow status view (with Pay button) on next visit.
            if registration_id and _as_bool((existing_registration or {}).get('auto_created_from_paper', False)):
                registration_record['auto_created_from_paper'] = False

            registrations_ref = db.reference('registrations')
            if registration_id:
                registrations_ref.child(registration_id).update(registration_record)
            else:
                new_registration_ref = registrations_ref.push(registration_record)
                registration_id = new_registration_ref.key

            stay_on_registration_raw = registration_data.get('stay_on_registration', False)
            if isinstance(stay_on_registration_raw, str):
                stay_on_registration = stay_on_registration_raw.strip().lower() in ['1', 'true', 'yes', 'on']
            else:
                stay_on_registration = bool(stay_on_registration_raw)

            redirect_url = url_for('conference_registration', conference_id=conference_id)

            message = (
                'Conference registration updated successfully.'
                if existing_registration
                else 'Conference registration saved. You can now proceed to payment.'
            )

            return jsonify({
                'success': True,
                'registration_id': registration_id,
                'message': message,
                'redirect_url': redirect_url,
                'calculated_total_amount': expected_amount,
                'extra_paper_count': pricing['extra_paper_count'],
                'extra_paper_fee_total': pricing['extra_paper_fee_total']
            })

        flash('Please use the registration form on this page.', 'info')
        return redirect(url_for('conference_registration', conference_id=conference_id))

    except Exception as e:
        print(f"Error processing conference registration: {e}")
        import traceback
        traceback.print_exc()
        flash('Error processing registration. Please try again.', 'error')
        return redirect(url_for('conference_registration', conference_id=conference_id))

@app.route('/conferences/<conference_id>/payment/create', methods=['POST'])
@login_required
def conference_create_payment(conference_id):
    """Create payment only after paper approval unlocks the registration."""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            return jsonify({'success': False, 'error': 'Conference not found'}), 404

        payload = request.get_json(silent=True) or {}
        requested_registration_id = payload.get('registration_id')

        registration_id, registration = get_user_conference_registration(current_user.id, conference_id)
        if requested_registration_id and requested_registration_id != registration_id:
            requested_registration = db.reference(f'registrations/{requested_registration_id}').get()
            if (
                requested_registration
                and requested_registration.get('user_id') == current_user.id
                and requested_registration.get('conference_id') == conference_id
            ):
                registration_id = requested_registration_id
                registration = requested_registration

        # Backfill registration for accepted papers created through legacy submission flow.
        accepted_paper_id, accepted_submission = get_latest_accepted_conference_submission(
            current_user.id,
            conference_id
        )
        if accepted_submission and (
            not registration
            or not _as_bool(registration.get('payment_unlocked', False))
            or _safe_float((registration or {}).get('total_amount'), 0.0) <= 0
        ):
            ensured_registration_id, ensured_registration, _ = ensure_conference_registration_for_accepted_paper(
                current_user.id,
                conference_id,
                accepted_paper_id,
                accepted_submission
            )
            if ensured_registration_id and ensured_registration:
                registration_id = ensured_registration_id
                registration = ensured_registration

        if not registration:
            return jsonify({
                'success': False,
                'error': 'No registration found for this conference.'
            }), 404

        if registration.get('payment_status') == 'paid':
            return jsonify({
                'success': False,
                'error': 'This registration has already been paid.'
            }), 400

        if (registration.get('payment_status') or '').lower() == 'payment_initiated':
            return jsonify({
                'success': False,
                'error': 'Payment has already been started. Please complete the existing payment session.'
            }), 400

        if not _as_bool(registration.get('payment_unlocked', False)):
            return jsonify({
                'success': False,
                'error': 'Payment is locked until your paper is approved by admin.'
            }), 400

        fees = get_registration_fees() or {}
        registration = sync_conference_registration_pricing(
            registration_id=registration_id,
            registration_data=registration,
            user_id=current_user.id,
            conference_id=conference_id,
            fees=fees
        ) or registration

        total_amount = float(registration.get('total_amount') or 0)
        if total_amount <= 0:
            return jsonify({
                'success': False,
                'error': 'Invalid registration amount. Please update your registration.'
            }), 400

        payment_data = {
            'user_id': current_user.id,
            'full_name': registration.get('full_name') or current_user.full_name or current_user.email.split('@')[0],
            'email': registration.get('email') or current_user.email,
            'phone': registration.get('phone') or getattr(current_user, 'phone', ''),
            'total_amount': total_amount,
            'conference_name': registration.get('conference_name') or conference.get('basic_info', {}).get('name', 'Conference'),
            'conference_id': conference_id,
            'conference_code': registration.get('conference_code') or conference.get('conference_code', ''),
            'registration_type': registration.get('registration_type'),
            'registration_period': registration.get('registration_period'),
            'institution': registration.get('institution', ''),
            'country': registration.get('country', ''),
            'additional_items': {
                'extra_paper': registration.get('extra_paper', False),
                'extra_paper_count': registration.get('extra_paper_count', 0),
                'extra_paper_fee_per_item': registration.get('extra_paper_fee_per_item', EXTRA_PAPER_FEE_USD),
                'extra_paper_fee_total': registration.get('extra_paper_fee_total', 0),
                'workshop': registration.get('workshop', False),
                'banquet': registration.get('banquet', False)
            }
        }

        payment_result = create_payment_session(payment_data)
        if not payment_result.get('success'):
            return jsonify({
                'success': False,
                'error': payment_result.get('error', 'Payment initialization failed')
            }), 500

        transaction_reference = payment_result.get('transaction_reference', '')
        db.reference(f'registrations/{registration_id}').update({
            'payment_status': 'pending',
            'payment_method': 'yoco',
            'transaction_reference': transaction_reference,
            'payment_id': payment_result.get('payment_id'),
            'workflow_status': 'payment_initiated',
            'updated_at': datetime.now().isoformat()
        })

        session['pending_conference_registration'] = {
            'conference_id': conference_id,
            'registration_id': registration_id,
            'registration_data': {
                'registration_type': registration.get('registration_type'),
                'registration_period': registration.get('registration_period'),
                'total_amount': total_amount,
                'extra_paper': registration.get('extra_paper', False),
                'extra_paper_count': registration.get('extra_paper_count', 0),
                'extra_paper_fee_per_item': registration.get('extra_paper_fee_per_item', EXTRA_PAPER_FEE_USD),
                'extra_paper_fee_total': registration.get('extra_paper_fee_total', 0),
                'workshop': registration.get('workshop', False),
                'banquet': registration.get('banquet', False),
                'institution': registration.get('institution', ''),
                'country': registration.get('country', '')
            },
            'payment_data': payment_data,
            'transaction_reference': transaction_reference,
            'payment_id': payment_result.get('payment_id')
        }

        return jsonify({
            'success': True,
            'payment_url': payment_result.get('payment_url'),
            'transaction_reference': transaction_reference
        })

    except Exception as e:
        print(f"Error creating conference payment session: {e}")
        return jsonify({
            'success': False,
            'error': 'Internal server error'
        }), 500

def send_registration_confirmation_email(email_or_data, conference_name=None, registration_id=None, conference_code=None, full_name=None):
    """Send registration confirmation email.

    Supports both:
    1) send_registration_confirmation_email(email, conference_name, registration_id, conference_code)
    2) send_registration_confirmation_email(registration_data_dict, registration_id)  # legacy
    """
    try:
        if isinstance(email_or_data, dict):
            registration_data = email_or_data
            recipient_email = registration_data.get('email')
            conference_name_value = registration_data.get('conference_name', 'Conference')
            conference_code_value = registration_data.get('conference_code')
            full_name_value = registration_data.get('full_name', 'Participant')
            # Legacy call style passes registration_id as the second positional arg.
            registration_id_value = registration_id if registration_id is not None else conference_name
        else:
            recipient_email = email_or_data
            conference_name_value = conference_name or 'Conference'
            conference_code_value = conference_code
            registration_id_value = registration_id
            full_name_value = full_name or 'Participant'

        if not recipient_email:
            return

        subject = f"Registration Confirmation - {conference_name_value}"
        body = f"""
        Dear {full_name_value},

        Thank you for registering for {conference_name_value}!
        {"Conference Code: " + conference_code_value if conference_code_value else ""}

        Your registration ID is: {registration_id_value}

        Your registration has been received successfully.

        If you have any questions, please contact our support team at admin@globalconferences.co.za.

        Thanks & regards,
        Global Conferences
        """

        # Use existing send_email function
        send_email([recipient_email], subject, body)

    except Exception as e:
        print(f"Error sending confirmation email: {e}")

@app.route('/conferences/<conference_id>/submit-paper', methods=['GET', 'POST'])
@login_required
def conference_paper_submission(conference_id):
    """Create a conference paper submission (up to 2 per user/conference; extra paper fee for 2nd)."""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            flash('Conference not found.', 'error')
            return redirect(url_for('conference_discover'))
        
        if not conference.get('settings', {}).get('paper_submission_enabled', False):
            flash('Paper submission is not enabled for this conference.', 'error')
            return redirect(url_for('conference_details', conference_id=conference_id))

        registration_id, existing_registration = get_user_conference_registration(current_user.id, conference_id)

        active_paper_id, active_submission = get_active_registration_submission(
            current_user.id,
            conference_id,
            registration_id=registration_id if registration_id else None
        )

        # Count how many active submissions the user already has
        existing_submission_count = get_conference_submission_count(current_user.id, conference_id)
        
        if request.method == 'GET':
            # Allow the user to submit additional papers (max 2).
            # If they already have 2 active submissions, block further ones.
            if existing_submission_count >= 2:
                flash(
                    'You have already submitted the maximum of 2 papers for this conference.',
                    'info'
                )
                return redirect(url_for('conference_registration', conference_id=conference_id))

            if existing_submission_count == 1 and active_submission:
                flash(
                    'You already have one submission. You may submit one additional paper '
                    '(a $50 extra paper fee will apply unless one paper is accepted).',
                    'info'
                )

            return render_template('conferences/paper_submission.html',
                                 conference=conference,
                                 conference_id=conference_id,
                                 paper=None,
                                 is_edit=False,
                                 form_action=url_for('conference_paper_submission', conference_id=conference_id),
                                 site_design=get_site_design())
        
        # POST request - process new paper submission
        try:
            if existing_submission_count >= 2:
                flash('You have already submitted the maximum of 2 papers for this conference.', 'info')
                return redirect(url_for('conference_registration', conference_id=conference_id))

            now_iso = datetime.now().isoformat()
            paper_data = {
                'conference_id': conference_id,
                'user_id': current_user.id,
                'user_email': current_user.email,
                'registration_id': registration_id or '',
                'paper_title': (request.form.get('paper_title') or '').strip(),
                'paper_abstract': (request.form.get('paper_abstract') or '').strip(),
                'presentation_type': (request.form.get('presentation_type') or '').strip(),
                'research_area': (request.form.get('research_area') or '').strip(),
                'keywords': [k.strip() for k in request.form.get('keywords', '').split(',') if k.strip()],
                'submitted_at': now_iso,
                'created_at': now_iso,
                'status': 'pending',
                'authors': [],
                'review_comments': '',
                'reviewed_by': '',
                'is_deleted': False,
                'updated_at': now_iso
            }

            # Process authors
            author_count = 0
            while f'authors[{author_count}][name]' in request.form:
                author = {
                    'name': request.form.get(f'authors[{author_count}][name]'),
                    'email': request.form.get(f'authors[{author_count}][email]'),
                    'institution': request.form.get(f'authors[{author_count}][institution]')
                }
                if all(author.values()):
                    paper_data['authors'].append(author)
                author_count += 1

            draft_paper = dict(paper_data)

            # Validate required fields
            required_fields = ['paper_title', 'paper_abstract', 'presentation_type', 'research_area']
            for field in required_fields:
                if not paper_data.get(field):
                    flash('Please fill in all required fields.', 'error')
                    return render_template('conferences/paper_submission.html',
                                         conference=conference,
                                         conference_id=conference_id,
                                         paper=draft_paper,
                                         is_edit=False,
                                         form_action=url_for('conference_paper_submission', conference_id=conference_id),
                                         site_design=get_site_design())

            if not paper_data['authors']:
                flash('At least one author is required.', 'error')
                return render_template('conferences/paper_submission.html',
                                     conference=conference,
                                     conference_id=conference_id,
                                     paper=draft_paper,
                                     is_edit=False,
                                     form_action=url_for('conference_paper_submission', conference_id=conference_id),
                                     site_design=get_site_design())

            # Handle paper file upload
            if 'paper_file' not in request.files:
                flash('Please upload a paper file.', 'error')
                return render_template('conferences/paper_submission.html',
                                     conference=conference,
                                     conference_id=conference_id,
                                     paper=draft_paper,
                                     is_edit=False,
                                     form_action=url_for('conference_paper_submission', conference_id=conference_id),
                                     site_design=get_site_design())

            file = request.files['paper_file']
            if not file or not file.filename:
                flash('Please select a paper file.', 'error')
                return render_template('conferences/paper_submission.html',
                                     conference=conference,
                                     conference_id=conference_id,
                                     paper=draft_paper,
                                     is_edit=False,
                                     form_action=url_for('conference_paper_submission', conference_id=conference_id),
                                     site_design=get_site_design())

            if not allowed_abstract_file(file.filename):
                flash('Only PDF and Word documents (.pdf, .doc, .docx, .odt, .rtf) are allowed.', 'error')
                return render_template('conferences/paper_submission.html',
                                     conference=conference,
                                     conference_id=conference_id,
                                     paper=draft_paper,
                                     is_edit=False,
                                     form_action=url_for('conference_paper_submission', conference_id=conference_id),
                                     site_design=get_site_design())

            # Read file data
            file_data = file.read()

            file_content_type = file.content_type
            if not file_content_type or file_content_type == 'application/octet-stream':
                guessed_ct, _ = mimetypes.guess_type(file.filename)
                file_content_type = guessed_ct or 'application/octet-stream'

            # Add file details to paper_data (without base64 content)
            paper_data.update({
                'file_data': None,
                'file_name': secure_filename(file.filename),
                'file_type': file_content_type,
                'file_size': len(file_data)
            })

            # Store paper in Firebase under conference-specific path
            papers_ref = db.reference(f'conferences/{conference_id}/paper_submissions')
            new_paper = papers_ref.push(paper_data)
            paper_id = new_paper.key

            # Upload to Firebase Storage
            try:
                bucket = storage.bucket()
                storage_path = f"papers/{conference_id}/{paper_id}/{secure_filename(file.filename)}"
                blob = bucket.blob(storage_path)
                blob.upload_from_string(file_data, content_type=file_content_type)
                blob.make_public()
                
                # Update database with storage details
                new_paper.update({
                    'file_storage_path': storage_path,
                    'file_url': blob.public_url
                })
            except Exception as storage_err:
                print(f"Error uploading paper to Firebase Storage: {str(storage_err)}")
                new_paper.delete()
                raise Exception(f"Failed to upload paper file to storage: {str(storage_err)}")

            # Store in user's submissions index for easy access
            upsert_user_conference_submission_index(current_user.id, conference_id, paper_id, {
                'conference_id': conference_id,
                'paper_id': paper_id,
                'registration_id': registration_id,
                'paper_title': paper_data['paper_title'],
                'conference_name': conference.get('basic_info', {}).get('name', 'Conference'),
                'status': 'pending',
                'is_deleted': False,
                'submitted_at': now_iso,
                'updated_at': now_iso
            })

            # Link paper state to conference registration workflow
            if registration_id and ((existing_registration.get('payment_status') or '').lower() not in ['paid', 'waived']):
                db.reference(f'registrations/{registration_id}').update({
                    'paper_submission_id': paper_id,
                    'paper_status': 'pending',
                    'payment_unlocked': False,
                    'workflow_status': 'paper_submitted',
                    'updated_at': datetime.now().isoformat()
                })
                refreshed_registration = db.reference(f'registrations/{registration_id}').get() or {}
                sync_conference_registration_pricing(
                    registration_id=registration_id,
                    registration_data=refreshed_registration,
                    user_id=current_user.id,
                    conference_id=conference_id
                )

            # Send confirmation email
            try:
                conference_name = conference.get('basic_info', {}).get('name', 'Conference')
                email_service.send_paper_confirmation({
                    'authors': paper_data['authors'],
                    'paper_title': paper_data['paper_title'],
                    'presentation_type': paper_data['presentation_type'],
                    'paper_id': paper_id,
                    'user_email': current_user.email,
                    'conference_name': conference_name
                })
            except Exception as e:
                print(f"Error sending confirmation email: {str(e)}")

            # Notify admin emails of new submission
            try:
                admin_emails = get_submission_notification_emails()
                if admin_emails:
                    email_service.send_submission_notification_to_admins(admin_emails, {
                        'paper_title': paper_data['paper_title'],
                        'paper_id': paper_id,
                        'conference_name': conference.get('basic_info', {}).get('name', 'Conference'),
                        'authors': paper_data.get('authors', []),
                        'submitter_email': current_user.email,
                        'presentation_type': paper_data.get('presentation_type', '')
                    })
            except Exception as e:
                print(f"Error sending submission notification to admins: {str(e)}")

            flash(
                f'Paper submitted to {conference.get("basic_info", {}).get("name", "Conference")}. '
                'Registration will unlock after admin accepts your paper.',
                'success'
            )
            return redirect(
                url_for(
                    'conference_submission_details',
                    conference_id=conference_id,
                    paper_id=paper_id
                )
            )
            
        except Exception as e:
            print(f"Error submitting paper: {str(e)}")
            flash(f'Error submitting paper: {str(e)}', 'error')
            return render_template('conferences/paper_submission.html',
                                 conference=conference,
                                 conference_id=conference_id,
                                 paper=None,
                                 is_edit=False,
                                 form_action=url_for('conference_paper_submission', conference_id=conference_id),
                                 site_design=get_site_design())
        
    except Exception as e:
        print(f"Error processing paper submission: {e}")
        flash('Error processing paper submission.', 'error')
        return redirect(url_for('conference_details', conference_id=conference_id))

@app.route('/conferences/<conference_id>/submissions/<paper_id>')
@login_required
def conference_submission_details(conference_id, paper_id):
    """Read a user's conference submission details."""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            flash('Conference not found.', 'error')
            return redirect(url_for('conference_discover'))

        paper = get_conference_submission_for_user(current_user.id, conference_id, paper_id, include_deleted=True)
        if not paper:
            flash('Submission not found.', 'error')
            return redirect(url_for('conference_registration', conference_id=conference_id))

        status = (paper.get('status') or '').lower()
        registration = None
        registration_id = paper.get('registration_id')
        if registration_id:
            registration = db.reference(f'registrations/{registration_id}').get()

        payment_status = ((registration or {}).get('payment_status') or '').lower()
        can_edit = (
            not paper.get('is_deleted')
            and status in ['pending', 'revision', 'rejected']
            and payment_status not in ['paid', 'waived']
        )
        can_withdraw = (
            not paper.get('is_deleted')
            and status not in ['accepted', 'withdrawn']
            and payment_status not in ['payment_initiated', 'paid', 'waived']
        )

        return render_template(
            'conferences/submission_detail.html',
            conference=conference,
            conference_id=conference_id,
            paper=paper,
            paper_id=paper_id,
            can_edit=can_edit,
            can_withdraw=can_withdraw,
            site_design=get_site_design()
        )
    except Exception as e:
        print(f"Error loading conference submission details: {e}")
        flash('Could not load submission details.', 'error')
        return redirect(url_for('conference_registration', conference_id=conference_id))

@app.route('/conferences/<conference_id>/submissions/<paper_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_conference_submission(conference_id, paper_id):
    """Update an existing conference submission (owner only)."""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            flash('Conference not found.', 'error')
            return redirect(url_for('conference_discover'))

        if not conference.get('settings', {}).get('paper_submission_enabled', False):
            flash('Paper submission is not enabled for this conference.', 'error')
            return redirect(url_for('conference_details', conference_id=conference_id))

        paper_ref = db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}')
        paper = paper_ref.get()
        if not paper or paper.get('user_id') != current_user.id or paper.get('is_deleted'):
            flash('Submission not found.', 'error')
            return redirect(url_for('conference_registration', conference_id=conference_id))

        status = (paper.get('status') or '').lower()
        if status not in ['pending', 'revision', 'rejected']:
            flash('This submission can no longer be edited.', 'error')
            return redirect(url_for('conference_submission_details', conference_id=conference_id, paper_id=paper_id))

        registration_id = paper.get('registration_id')
        if not registration_id:
            registration_id, _ = get_user_conference_registration(current_user.id, conference_id)

        registration = db.reference(f'registrations/{registration_id}').get() if registration_id else {}
        if ((registration or {}).get('payment_status') or '').lower() == 'paid':
            flash('Paid registrations cannot edit paper submissions.', 'error')
            return redirect(url_for('conference_submission_details', conference_id=conference_id, paper_id=paper_id))

        if request.method == 'GET':
            return render_template(
                'conferences/paper_submission.html',
                conference=conference,
                conference_id=conference_id,
                paper=paper,
                paper_id=paper_id,
                is_edit=True,
                form_action=url_for('edit_conference_submission', conference_id=conference_id, paper_id=paper_id),
                site_design=get_site_design()
            )

        now_iso = datetime.now().isoformat()
        updated_paper = {
            'paper_title': (request.form.get('paper_title') or '').strip(),
            'paper_abstract': (request.form.get('paper_abstract') or '').strip(),
            'presentation_type': (request.form.get('presentation_type') or '').strip(),
            'research_area': (request.form.get('research_area') or '').strip(),
            'keywords': [k.strip() for k in request.form.get('keywords', '').split(',') if k.strip()],
            'authors': []
        }

        author_count = 0
        while f'authors[{author_count}][name]' in request.form:
            author = {
                'name': request.form.get(f'authors[{author_count}][name]'),
                'email': request.form.get(f'authors[{author_count}][email]'),
                'institution': request.form.get(f'authors[{author_count}][institution]')
            }
            if all(author.values()):
                updated_paper['authors'].append(author)
            author_count += 1

        draft_paper = dict(paper)
        draft_paper.update(updated_paper)

        required_fields = ['paper_title', 'paper_abstract', 'presentation_type', 'research_area']
        for field in required_fields:
            if not updated_paper.get(field):
                flash('Please fill in all required fields.', 'error')
                return render_template(
                    'conferences/paper_submission.html',
                    conference=conference,
                    conference_id=conference_id,
                    paper=draft_paper,
                    paper_id=paper_id,
                    is_edit=True,
                    form_action=url_for('edit_conference_submission', conference_id=conference_id, paper_id=paper_id),
                    site_design=get_site_design()
                )

        if not updated_paper['authors']:
            flash('At least one author is required.', 'error')
            return render_template(
                'conferences/paper_submission.html',
                conference=conference,
                conference_id=conference_id,
                paper=draft_paper,
                paper_id=paper_id,
                is_edit=True,
                form_action=url_for('edit_conference_submission', conference_id=conference_id, paper_id=paper_id),
                site_design=get_site_design()
            )

        new_file = request.files.get('paper_file')
        file_update = {}
        if new_file and new_file.filename:
            if not allowed_abstract_file(new_file.filename):
                flash('Only PDF and Word documents (.pdf, .doc, .docx, .odt, .rtf) are allowed.', 'error')
                return render_template(
                    'conferences/paper_submission.html',
                    conference=conference,
                    conference_id=conference_id,
                    paper=draft_paper,
                    paper_id=paper_id,
                    is_edit=True,
                    form_action=url_for('edit_conference_submission', conference_id=conference_id, paper_id=paper_id),
                    site_design=get_site_design()
                )

            # Preserve the current file in file_history before overwriting
            file_history = paper.get('file_history', []) or []
            if isinstance(file_history, dict):
                file_history = list(file_history.values())
            if paper.get('file_data') or paper.get('file_storage_path'):
                file_history.append({
                    'file_data': paper.get('file_data'),
                    'file_storage_path': paper.get('file_storage_path'),
                    'file_url': paper.get('file_url'),
                    'file_name': paper.get('file_name', 'paper.pdf'),
                    'file_type': paper.get('file_type', 'application/pdf'),
                    'file_size': paper.get('file_size', 0),
                    'uploaded_at': paper.get('submitted_at') or paper.get('updated_at') or now_iso,
                    'version': len(file_history) + 1
                })

            file_bytes = new_file.read()
            new_content_type = new_file.content_type
            if not new_content_type or new_content_type == 'application/octet-stream':
                guessed_ct, _ = mimetypes.guess_type(new_file.filename)
                new_content_type = guessed_ct or 'application/octet-stream'

            # Upload the revision file to Storage
            try:
                bucket = storage.bucket()
                storage_path = f"papers/{conference_id}/{paper_id}/{secure_filename(new_file.filename)}"
                blob = bucket.blob(storage_path)
                blob.upload_from_string(file_bytes, content_type=new_content_type)
                blob.make_public()
                
                file_update = {
                    'file_data': None,
                    'file_storage_path': storage_path,
                    'file_url': blob.public_url,
                    'file_name': secure_filename(new_file.filename),
                    'file_type': new_content_type,
                    'file_size': len(file_bytes),
                    'file_history': file_history
                }
            except Exception as storage_err:
                print(f"Error uploading revision to Firebase Storage: {str(storage_err)}")
                flash(f"Failed to upload revision to storage: {str(storage_err)}", 'error')
                return render_template(
                    'conferences/paper_submission.html',
                    conference=conference,
                    conference_id=conference_id,
                    paper=draft_paper,
                    paper_id=paper_id,
                    is_edit=True,
                    form_action=url_for('edit_conference_submission', conference_id=conference_id, paper_id=paper_id),
                    site_design=get_site_design()
                )

        update_data = {
            'paper_title': updated_paper['paper_title'],
            'paper_abstract': updated_paper['paper_abstract'],
            'presentation_type': updated_paper['presentation_type'],
            'research_area': updated_paper['research_area'],
            'keywords': updated_paper['keywords'],
            'authors': updated_paper['authors'],
            'status': 'pending',
            'review_comments': '',
            'reviewed_by': '',
            'submitted_at': now_iso,
            'updated_at': now_iso
        }
        update_data.update(file_update)
        paper_ref.update(update_data)

        upsert_user_conference_submission_index(current_user.id, conference_id, paper_id, {
            'conference_id': conference_id,
            'paper_id': paper_id,
            'registration_id': registration_id,
            'paper_title': update_data['paper_title'],
            'conference_name': conference.get('basic_info', {}).get('name', 'Conference'),
            'status': 'pending',
            'is_deleted': False,
            'submitted_at': now_iso,
            'updated_at': now_iso
        })

        if registration_id and ((registration or {}).get('payment_status') or '').lower() != 'paid':
            db.reference(f'registrations/{registration_id}').update({
                'paper_submission_id': paper_id,
                'paper_status': 'pending',
                'payment_unlocked': False,
                'workflow_status': 'paper_submitted',
                'updated_at': now_iso
            })

        flash('Submission updated successfully. Waiting for admin review.', 'success')
        return redirect(url_for('conference_submission_details', conference_id=conference_id, paper_id=paper_id))
    except Exception as e:
        print(f"Error editing conference submission: {e}")
        flash('Could not update submission.', 'error')
        return redirect(url_for('conference_registration', conference_id=conference_id))

@app.route('/conferences/<conference_id>/submissions/<paper_id>/withdraw', methods=['POST'])
@login_required
def withdraw_conference_submission(conference_id, paper_id):
    """Soft-delete/withdraw a conference submission (owner only)."""
    try:
        paper_ref = db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}')
        paper = paper_ref.get()
        if not paper or paper.get('user_id') != current_user.id or paper.get('is_deleted'):
            flash('Submission not found.', 'error')
            return redirect(url_for('conference_registration', conference_id=conference_id))

        status = (paper.get('status') or '').lower()
        if status == 'accepted':
            flash('Accepted submissions cannot be withdrawn.', 'error')
            return redirect(url_for('conference_submission_details', conference_id=conference_id, paper_id=paper_id))

        registration_id = paper.get('registration_id')
        registration = db.reference(f'registrations/{registration_id}').get() if registration_id else {}
        payment_status = ((registration or {}).get('payment_status') or '').lower()
        if payment_status in ['payment_initiated', 'paid']:
            flash('Submission cannot be withdrawn after payment has started.', 'error')
            return redirect(url_for('conference_submission_details', conference_id=conference_id, paper_id=paper_id))

        now_iso = datetime.now().isoformat()
        paper_ref.update({
            'status': 'withdrawn',
            'is_deleted': True,
            'withdrawn_at': now_iso,
            'deleted_at': now_iso,
            'updated_at': now_iso
        })

        user_submissions_ref = db.reference(f'user_paper_submissions/{current_user.id}')
        indexed_submissions = user_submissions_ref.get() or {}
        for index_id, indexed_submission in indexed_submissions.items():
            if (
                indexed_submission
                and indexed_submission.get('conference_id') == conference_id
                and indexed_submission.get('paper_id') == paper_id
            ):
                user_submissions_ref.child(index_id).update({
                    'status': 'withdrawn',
                    'is_deleted': True,
                    'updated_at': now_iso
                })

        if registration_id and payment_status != 'paid':
            db.reference(f'registrations/{registration_id}').update({
                'paper_submission_id': '',
                'paper_status': 'not_submitted',
                'payment_unlocked': False,
                'workflow_status': 'paper_withdrawn',
                'updated_at': now_iso
            })
            refreshed_registration = db.reference(f'registrations/{registration_id}').get() or {}
            sync_conference_registration_pricing(
                registration_id=registration_id,
                registration_data=refreshed_registration,
                user_id=current_user.id,
                conference_id=conference_id
            )

        flash('Submission withdrawn. You can submit a new paper when ready.', 'success')
        return redirect(url_for('conference_registration', conference_id=conference_id))
    except Exception as e:
        print(f"Error withdrawing submission: {e}")
        flash('Could not withdraw submission.', 'error')
        return redirect(url_for('conference_registration', conference_id=conference_id))

@app.route('/conferences/<conference_id>/submissions/<paper_id>/download')
@login_required
def download_conference_submission(conference_id, paper_id):
    """Download a user's own conference paper PDF."""
    try:
        paper = get_conference_submission_for_user(
            current_user.id,
            conference_id,
            paper_id,
            include_deleted=True
        )
        if not paper:
            flash('Submission not found.', 'error')
            return redirect(url_for('conference_registration', conference_id=conference_id))

        file_bytes = None
        file_storage_path = paper.get('file_storage_path')
        if file_storage_path:
            try:
                bucket = storage.bucket()
                blob = bucket.blob(file_storage_path)
                file_bytes = blob.download_as_bytes()
            except Exception as storage_err:
                print(f"Error downloading file from Firebase Storage: {storage_err}")
                flash('Could not download file from storage.', 'error')
                return redirect(url_for('conference_submission_details', conference_id=conference_id, paper_id=paper_id))
        else:
            file_data = paper.get('file_data')
            if not file_data:
                flash('Paper file not found.', 'error')
                return redirect(url_for('conference_submission_details', conference_id=conference_id, paper_id=paper_id))
            try:
                file_bytes = base64.b64decode(file_data)
            except Exception as e:
                print(f"Error decoding base64 file data: {e}")
                flash('Error processing file data.', 'error')
                return redirect(url_for('conference_submission_details', conference_id=conference_id, paper_id=paper_id))

        file_obj = io.BytesIO(file_bytes)
        original_filename = paper.get('file_name', 'paper.pdf')
        safe_filename = secure_filename(original_filename)

        mimetype = paper.get('file_type')
        if not mimetype or mimetype == 'application/octet-stream':
            guessed_mimetype, _ = mimetypes.guess_type(original_filename)
            mimetype = guessed_mimetype or 'application/pdf'

        response = send_file(
            file_obj,
            mimetype=mimetype,
            as_attachment=True,
            download_name=safe_filename,
            max_age=0
        )
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        return response
    except Exception as e:
        print(f"Error downloading conference submission: {e}")
        flash('Could not download submission file.', 'error')
        return redirect(url_for('conference_registration', conference_id=conference_id))

@app.route('/conferences/<conference_id>/submissions/<paper_id>/submit-full-paper', methods=['GET', 'POST'])
@login_required
def submit_full_paper(conference_id, paper_id):
    """Submit or update a full paper for an accepted abstract."""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            flash('Conference not found.', 'error')
            return redirect(url_for('conference_discover'))

        # Get the abstract submission
        paper = get_conference_submission_for_user(current_user.id, conference_id, paper_id)
        if not paper:
            flash('Submission not found.', 'error')
            return redirect(url_for('conference_registration', conference_id=conference_id))

        # Check if abstract is accepted
        if (paper.get('status') or '').lower() != 'accepted':
            flash('Only accepted abstracts can have full papers submitted.', 'error')
            return redirect(url_for('conference_submission_details', conference_id=conference_id, paper_id=paper_id))

        # Check if registration is paid
        registration_id = paper.get('registration_id')
        registration = db.reference(f'registrations/{registration_id}').get() if registration_id else {}
        payment_status = ((registration or {}).get('payment_status') or '').lower()
        
        if payment_status not in ['paid', 'waived']:
            flash('You must complete payment to submit your full paper.', 'error')
            return redirect(url_for('conference_submission_details', conference_id=conference_id, paper_id=paper_id))

        if request.method == 'GET':
            return render_template(
                'conferences/full_paper_submission.html',
                conference=conference,
                conference_id=conference_id,
                paper_id=paper_id,
                paper=paper,
                site_design=get_site_design()
            )

        # POST request - process full paper upload
        if 'full_paper_file' not in request.files:
            return jsonify({'success': False, 'message': 'No file provided'}), 400

        file = request.files['full_paper_file']
        if not file or not file.filename:
            return jsonify({'success': False, 'message': 'Please select a file'}), 400

        if not allowed_abstract_file(file.filename):
            return jsonify({'success': False, 'message': 'Only PDF and Word documents (.pdf, .doc, .docx, .odt, .rtf) are allowed'}), 400

        file_data = file.read()
        max_size = 10 * 1024 * 1024  # 10MB
        if len(file_data) > max_size:
            return jsonify({'success': False, 'message': 'File size must be less than 10MB'}), 400

        file_content_type = file.content_type
        if not file_content_type or file_content_type == 'application/octet-stream':
            guessed_ct, _ = mimetypes.guess_type(file.filename)
            file_content_type = guessed_ct or 'application/octet-stream'

        now_iso = datetime.now().isoformat()

        # Upload to Firebase Storage
        try:
            bucket = storage.bucket()
            storage_path = f"full_papers/{conference_id}/{paper_id}/{secure_filename(file.filename)}"
            blob = bucket.blob(storage_path)
            blob.upload_from_string(file_data, content_type=file_content_type)
            blob.make_public()
            
            # Update database with full paper details
            paper_ref = db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}')
            paper_ref.update({
                'full_paper_url': blob.public_url,
                'full_paper_storage_path': storage_path,
                'full_paper_name': secure_filename(file.filename),
                'full_paper_type': file_content_type,
                'full_paper_size': len(file_data),
                'full_paper_submitted_at': now_iso
            })

            # Send confirmation email
            try:
                conference_name = conference.get('basic_info', {}).get('name', 'Conference')
                email_service.send_full_paper_confirmation({
                    'authors': paper.get('authors', []),
                    'paper_title': paper['paper_title'],
                    'paper_id': paper_id,
                    'user_email': current_user.email,
                    'conference_name': conference_name,
                    'full_paper_submitted_at': now_iso
                })
            except Exception as e:
                print(f"Error sending full paper confirmation email: {str(e)}")

            # Notify admin emails of full paper submission
            try:
                admin_emails = get_submission_notification_emails()
                if admin_emails:
                    email_service.send_full_paper_submission_notification_to_admins(admin_emails, {
                        'paper_title': paper['paper_title'],
                        'paper_id': paper_id,
                        'conference_name': conference_name,
                        'authors': paper.get('authors', []),
                        'submitter_email': current_user.email
                    })
            except Exception as e:
                print(f"Error sending full paper submission notification to admins: {str(e)}")

            return jsonify({
                'success': True,
                'message': 'Full paper submitted successfully',
                'redirect_url': url_for('dashboard')
            }), 200

        except Exception as storage_err:
            print(f"Error uploading full paper to Firebase Storage: {str(storage_err)}")
            return jsonify({'success': False, 'message': f'Failed to upload file: {str(storage_err)}'}), 500

    except Exception as e:
        print(f"Error processing full paper submission: {e}")
        return jsonify({'success': False, 'message': 'Error processing submission'}), 500

@app.route('/conferences/<conference_id>/submissions/<paper_id>/download-full-paper')
@login_required
def download_full_paper(conference_id, paper_id):
    """Download the full paper PDF."""
    try:
        if current_user.is_admin:
            paper = db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}').get()
        else:
            paper = get_conference_submission_for_user(
                current_user.id,
                conference_id,
                paper_id,
                include_deleted=True
            )
        if not paper:
            flash('Submission not found.', 'error')
            return redirect(url_for('conference_registration', conference_id=conference_id))

        file_bytes = None
        file_storage_path = paper.get('full_paper_storage_path')
        
        if not file_storage_path:
            flash('Full paper not found.', 'error')
            return redirect(url_for('conference_submission_details', conference_id=conference_id, paper_id=paper_id))

        try:
            bucket = storage.bucket()
            blob = bucket.blob(file_storage_path)
            file_bytes = blob.download_as_bytes()
        except Exception as storage_err:
            print(f"Error downloading full paper from Firebase Storage: {storage_err}")
            flash('Could not download file from storage.', 'error')
            return redirect(url_for('conference_submission_details', conference_id=conference_id, paper_id=paper_id))

        file_obj = io.BytesIO(file_bytes)
        original_filename = paper.get('full_paper_name', 'full_paper.pdf')
        safe_filename = secure_filename(original_filename)

        mimetype = paper.get('full_paper_type')
        if not mimetype or mimetype == 'application/octet-stream':
            guessed_mimetype, _ = mimetypes.guess_type(original_filename)
            mimetype = guessed_mimetype or 'application/pdf'

        response = send_file(
            file_obj,
            mimetype=mimetype,
            as_attachment=True,
            download_name=safe_filename,
            max_age=0
        )
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        return response
    except Exception as e:
        print(f"Error downloading full paper: {e}")
        flash('Could not download full paper.', 'error')
        return redirect(url_for('conference_registration', conference_id=conference_id))

@app.route('/admin/conferences')
@login_required
@admin_required
def admin_conferences():
    """Admin conference management dashboard"""
    try:
        conferences = get_all_conferences()
        
        # Get all registrations from the global registrations node
        all_registrations_ref = db.reference('registrations')
        all_registrations = all_registrations_ref.get() or {}
        
        # Use South African Standard Time (UTC+02:00) for all comparisons
        sast_tz = pytz.timezone('Africa/Johannesburg')
        now = datetime.now(sast_tz)
        
        # Helper to parse to SAST aware datetimes
        def _parse_date(value):
            """Parse to timezone-aware datetime in SAST."""
            try:
                if not value:
                    return None
                text = str(value)
                dt = None
                try:
                    dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
                except Exception:
                    dt = datetime.strptime(text, '%Y-%m-%d')
                if getattr(dt, 'tzinfo', None) is None:
                    dt = sast_tz.localize(dt)
                else:
                    dt = dt.astimezone(sast_tz)
                return dt
            except Exception:
                return None
        
        # Categorize conferences by status with auto-date-based filtering
        active_conferences = {}
        upcoming_conferences = {}
        past_conferences = {}
        
        for conf_id, conf_data in conferences.items():
            if not conf_data or 'basic_info' not in conf_data:
                continue
                
            basic_info = conf_data['basic_info']
            
            # Parse dates
            start_dt = _parse_date(basic_info.get('start_date'))
            end_dt = _parse_date(basic_info.get('end_date'))
            
            # Get admin-provided status
            admin_status = (basic_info.get('status') or '').strip().lower()
            
            # AUTO-COMPUTE status based on dates (prioritize date-based logic)
            computed_status = None
            if start_dt and end_dt:
                if now > end_dt:
                    # Conference has ENDED - ALWAYS mark as past
                    computed_status = 'past'
                elif now < start_dt:
                    # Conference hasn't STARTED yet
                    if admin_status == 'active':
                        computed_status = 'active'
                    else:
                        computed_status = 'upcoming'
                else:
                    # Conference is ONGOING
                    computed_status = 'active'
            elif end_dt and now > end_dt:
                computed_status = 'past'
            elif start_dt and now < start_dt:
                computed_status = 'upcoming'
            else:
                # No dates available, use admin status
                computed_status = admin_status if admin_status else 'draft'
            
            # Update the status in conf_data
            conf_data['basic_info']['status'] = computed_status
            
            # Ensure past conferences have registration/submission disabled
            if computed_status == 'past':
                if 'settings' not in conf_data:
                    conf_data['settings'] = {}
                conf_data['settings']['registration_enabled'] = False
                conf_data['settings']['paper_submission_enabled'] = False
            
            # Count registrations for this conference from global registrations
            registration_count = 0
            for reg_id, reg_data in all_registrations.items():
                if reg_data and reg_data.get('conference_id') == conf_id:
                    registration_count += 1
            
            conf_data['registration_count'] = registration_count
            
            # Categorize based on computed status
            if computed_status == 'active':
                active_conferences[conf_id] = conf_data
            elif computed_status == 'upcoming':
                upcoming_conferences[conf_id] = conf_data
            elif computed_status == 'past':
                past_conferences[conf_id] = conf_data
        
        return render_template('admin/conferences.html',
                             conferences=conferences,
                             active_conferences=active_conferences,
                             upcoming_conferences=upcoming_conferences,
                             past_conferences=past_conferences,
                             current_year=datetime.now().year,
                             site_design=get_site_design())
    except Exception as e:
        print(f"Error loading conferences: {e}")
        flash('Error loading conferences.', 'error')
        return render_template('admin/conferences.html',
                             conferences={},
                             active_conferences={},
                             upcoming_conferences={},
                             past_conferences={},
                             current_year=datetime.now().year,
                             site_design=get_site_design())

@app.route('/admin/conferences/create', methods=['POST'])
@login_required
@admin_required
def create_conference():
    """Create a new conference"""
    try:
        # Get form data
        conference_data = {
            'basic_info': {
                'name': request.form.get('name', '').strip(),
                'description': request.form.get('description', '').strip(),
                'theme': request.form.get('theme', '').strip(),
                'year': int(request.form.get('year', datetime.now().year)),
                'abbreviation': request.form.get('abbreviation', '').strip(),
                'status': request.form.get('status', 'draft'),
                'event_type': request.form.get('event_type', 'in-person'),
                'start_date': request.form.get('start_date', ''),
                'end_date': request.form.get('end_date', ''),
                'location': request.form.get('location', '').strip(),
                'venue_name': request.form.get('venue_name', '').strip() or request.form.get('venue', '').strip(),
                'website': request.form.get('website', '').strip(),
                'image_url': request.form.get('image_url', '').strip(),
                'hero_style': request.form.get('hero_style', 'background').strip(),
                'timezone': 'UTC'
            },
            'settings': {
                'registration_enabled': request.form.get('registration_enabled') == 'on',
                'paper_submission_enabled': request.form.get('paper_submission_enabled') == 'on',
                'gallery_enabled': request.form.get('gallery_enabled') == 'on',
                'email_notifications': request.form.get('email_notifications') == 'on',
                'max_registrations': 1000,
                'max_paper_submissions': 500
            },
            'metadata': {
                'created_at': datetime.now().isoformat(),
                'created_by': current_user.email,
                'version': '1.0.0'
            }
        }
        
        # Validate required fields
        if not conference_data['basic_info']['name']:
            flash('Conference name is required.', 'error')
            return redirect(url_for('admin_conferences'))
        
        # Create conference with auto-generated code
        result = create_conference_with_code(conference_data)
        
        if result['success']:
            flash(f'Conference "{conference_data["basic_info"]["name"]}" created successfully with code: {result["conference_code"]}', 'success')
        else:
            flash(f'Error creating conference: {result.get("error", "Unknown error")}', 'error')
            
    except Exception as e:
        print(f"Error creating conference: {e}")
        flash('Error creating conference.', 'error')
    
    return redirect(url_for('admin_conferences'))

@app.route('/admin/conferences/add-2026-2027', methods=['POST'])
@login_required
@admin_required
def add_conferences_2026_2027():
    """Add the two conferences for 2026 and 2027"""
    try:
        results = []
        
        # Conference 1: ICETL-2026
        conference_2026 = {
            'basic_info': {
                'name': 'International Conference on Social Science, Education and Learning (ICETL-2026)',
                'description': '''Join the premier Social Science and education conference 2026. Taking place virtually on the 21st – 24th July 2026, the international social sciences and education conference 2026 will host the international community from social and behavioural scientists, educators, representatives of non-profit and government organizations, and other stakeholders to discuss such topics as adult education, pedagogy, ICT, inclusive education, and more.

We invite the international community to take an active role in shaping the future of education. Share your research findings, exchange ideas with fellow academic members, expand your network, and get inspired. The conference will be held every year to make it an ideal platform for people to share views and experiences in education and the related areas.

Toronto, the capital of the province of Ontario, is a major Canadian city along Lake Ontario's northwestern shore. It's a dynamic metropolis with a core of soaring skyscrapers, all dwarfed by the iconic, free-standing CN Tower. Toronto also has many green spaces, from the orderly oval of Queen's Park to 400-acre High Park and its trails, sports facilities and zoo. This is the excellent location for providing academic platforms to share related innovations & practices in pedagogy and explore educational technologies and, at the same time, network for future collaborations in education.''',
                'year': 2026,
                'abbreviation': 'ICETL',
                'status': 'upcoming',
                'event_type': 'virtual',
                'start_date': '2026-07-21',
                'end_date': '2026-07-24',
                'location': 'Toronto, Ontario, Canada',
                'website': '',
                'timezone': 'UTC'
            },
            'settings': {
                'registration_enabled': True,
                'paper_submission_enabled': True,
                'gallery_enabled': True,
                'email_notifications': True,
                'max_registrations': 1000,
                'max_paper_submissions': 500
            },
            'metadata': {
                'created_at': datetime.now().isoformat(),
                'created_by': current_user.email,
                'version': '1.0.0'
            }
        }
        
        result_2026 = create_conference_with_code(conference_2026)
        if result_2026['success']:
            results.append(f"✓ ICETL-2026 created successfully (Code: {result_2026['conference_code']})")
        else:
            results.append(f"✗ ICETL-2026 failed: {result_2026.get('error', 'Unknown error')}")
        
        # Conference 2: ICIRT-2027
        conference_2027 = {
            'basic_info': {
                'name': 'International Conference on Innovation, Robotics and Applied Technology (ICIRT-2027)',
                'description': '''International Conference on Innovation, Robotics and Applied Technology (ICIRT - 2027) will be held virtually during the 26th - 29th Jan 2027. ICIRT is to bring together innovative academics and industrial experts in the field of Science Technology and Management to a common forum. This Conference is Organized by the Global Institute on Innovative Research (GIIR).

The primary goal of the conference is to promote research and developmental activities in Control, Automation, Robotics and Vision Engineering. In addition, it aims to promote scientific information interchange between researchers, developers, engineers, students, and practitioners working in and around the world. The conference will be held every year to make it an ideal platform for people to share views and experiences in Control, Automation, Robotics and Vision Engineering related areas.

Rio de Janeiro is a huge seaside city in Brazil, famed for its Copacabana and Ipanema beaches, 38m Christ the Redeemer statue atop Mount Corcovado and for Sugarloaf Mountain, a granite peak with cable cars to its summit. The city is also known for its sprawling favelas (shanty towns). Its raucous Carnaval festival, featuring parade floats, flamboyant costumes and samba dancers, is considered the world's largest. This is the excellent location for providing academic platforms thus offering an ideal opportunity for networking for future collaboration at an international level.''',
                'year': 2027,
                'abbreviation': 'ICIRT',
                'status': 'upcoming',
                'event_type': 'virtual',
                'start_date': '2027-01-26',
                'end_date': '2027-01-29',
                'location': 'Rio de Janeiro, Brazil',
                'website': '',
                'timezone': 'UTC'
            },
            'settings': {
                'registration_enabled': True,
                'paper_submission_enabled': True,
                'gallery_enabled': True,
                'email_notifications': True,
                'max_registrations': 1000,
                'max_paper_submissions': 500
            },
            'metadata': {
                'created_at': datetime.now().isoformat(),
                'created_by': current_user.email,
                'version': '1.0.0'
            }
        }
        
        result_2027 = create_conference_with_code(conference_2027)
        if result_2027['success']:
            results.append(f"✓ ICIRT-2027 created successfully (Code: {result_2027['conference_code']})")
        else:
            results.append(f"✗ ICIRT-2027 failed: {result_2027.get('error', 'Unknown error')}")
        
        flash(' | '.join(results), 'success' if all('✓' in r for r in results) else 'warning')
        
    except Exception as e:
        print(f"Error adding conferences: {e}")
        import traceback
        traceback.print_exc()
        flash(f'Error adding conferences: {str(e)}', 'error')
    
    return redirect(url_for('admin_conferences'))

@app.route('/admin/conferences/<conference_id>')
@login_required
@admin_required
def admin_conference_details(conference_id):
    """Admin conference details and management"""
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            flash('Conference not found.', 'error')
            return redirect(url_for('admin_conferences'))
        
        # Get all registrations from the global registrations node
        all_registrations_ref = db.reference('registrations')
        all_registrations = all_registrations_ref.get() or {}
        
        # Filter registrations for this specific conference
        conference_registrations = {}
        for reg_id, reg_data in all_registrations.items():
            if reg_data and reg_data.get('conference_id') == conference_id:
                # Ensure all required fields exist with defaults
                reg_data.setdefault('full_name', '')
                reg_data.setdefault('email', '')
                reg_data.setdefault('institution', '')
                reg_data.setdefault('registration_type', '')
                reg_data.setdefault('payment_status', 'pending')
                reg_data.setdefault('created_at', '')
                conference_registrations[reg_id] = reg_data

        # Map each user to their papers in this conference: id + title (for admin table)
        papers_ref = db.reference(f'conferences/{conference_id}/paper_submissions')
        all_papers = papers_ref.get() or {}
        user_papers = {}
        for paper_id, paper in all_papers.items():
            if not paper:
                continue
            if paper.get('is_deleted') or (paper.get('status') or '').lower() == 'withdrawn':
                continue
            uid = paper.get('user_id') or paper.get('submitted_by') or ''
            if not uid:
                continue
            title = (paper.get('paper_title') or paper.get('title') or '').strip() or 'Untitled'
            user_papers.setdefault(uid, []).append({
                'paper_id': paper_id,
                'paper_title': title,
            })
        for uid in user_papers:
            user_papers[uid].sort(key=lambda x: x.get('paper_id') or '')

        for _reg_id, reg_data in conference_registrations.items():
            uid = (reg_data.get('user_id') or '').strip()
            if uid and uid in user_papers:
                reg_data['_author_papers'] = user_papers[uid]
                reg_data['_author_submission_count'] = len(user_papers[uid])
            else:
                reg_data['_author_papers'] = []
                reg_data['_author_submission_count'] = 0
        
        session_chairs = db.reference(f'conferences/{conference_id}/session_chairs').get() or {}
        published_papers = _get_published_papers_for_conference(conference_id, include_admin_fields=True)
        accepted_submissions = _get_accepted_submissions_for_conference(conference_id)

        return render_template(
            'admin/conference_details.html',
            conference=conference,
            conference_id=conference_id,
            registrations=conference_registrations,
            session_chairs=session_chairs,
            published_papers=published_papers,
            accepted_submissions=accepted_submissions,
            conference_programme_display=resolve_conference_programme(conference),
            conference_programme_is_custom=bool(
                str(conference.get('programme') or '').strip()
            ),
            site_design=get_site_design(),
        )
    except Exception as e:
        print(f"Error loading conference details: {e}")
        flash('Error loading conference details.', 'error')
        return redirect(url_for('admin_conferences'))

@app.route('/admin/conferences/<conference_id>/delete', methods=['DELETE'])
@login_required
@admin_required
def delete_conference(conference_id):
    """Delete a conference"""
    try:
        # Check if conference exists
        conference = get_conference_data(conference_id)
        if not conference:
            return jsonify({'success': False, 'error': 'Conference not found'}), 404
        
        # Check if conference has registrations from global registrations node
        all_registrations_ref = db.reference('registrations')
        all_registrations = all_registrations_ref.get() or {}
        
        # Count registrations for this conference
        has_registrations = False
        for reg_id, reg_data in all_registrations.items():
            if reg_data and reg_data.get('conference_id') == conference_id:
                has_registrations = True
                break
        
        if has_registrations:
            return jsonify({'success': False, 'error': 'Cannot delete conference with existing registrations'}), 400
        
        # Delete conference
        conference_ref = db.reference(f'conferences/{conference_id}')
        conference_ref.delete()
        
        return jsonify({'success': True, 'message': 'Conference deleted successfully'})
        
    except Exception as e:
        print(f"Error deleting conference: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conferences/<conference_id>/settings', methods=['POST'])
@login_required
@admin_required
def update_conference_settings(conference_id):
    """Update conference settings"""
    try:
        # Check if conference exists
        conference = get_conference_data(conference_id)
        if not conference:
            flash('Conference not found.', 'error')
            return redirect(url_for('admin_conference_details', conference_id=conference_id))
        
        # Update settings
        settings_ref = db.reference(f'conferences/{conference_id}/settings')
        settings_data = {
            'registration_enabled': request.form.get('registration_enabled') == 'on',
            'paper_submission_enabled': request.form.get('paper_submission_enabled') == 'on',
            'gallery_enabled': request.form.get('gallery_enabled') == 'on',
            'email_notifications': request.form.get('email_notifications') == 'on',
            'max_registrations': int(request.form.get('max_registrations', 1000)),
            'max_paper_submissions': int(request.form.get('max_paper_submissions', 500))
        }
        
        settings_ref.update(settings_data)
        flash('Conference settings updated successfully.', 'success')
        
    except Exception as e:
        print(f"Error updating conference settings: {e}")
        flash('Error updating conference settings.', 'error')
    
    return redirect(url_for('admin_conference_details', conference_id=conference_id))

@app.route('/admin/conferences/<conference_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_conference(conference_id):
    """Edit conference details"""
    try:
        # Get conference data
        conference = get_conference_data(conference_id)
        if not conference:
            flash('Conference not found.', 'error')
            return redirect(url_for('admin_conferences'))
        
        if request.method == 'POST':
            # Update conference data
            basic_info = {
                'name': request.form.get('name', '').strip(),
                'description': request.form.get('description', '').strip(),
                'theme': request.form.get('theme', '').strip(),
                'year': int(request.form.get('year', conference['basic_info'].get('year', datetime.now().year))),
                'abbreviation': request.form.get('abbreviation', '').strip(),
                'status': request.form.get('status', conference['basic_info'].get('status', 'draft')),
                'event_type': request.form.get('event_type', conference['basic_info'].get('event_type', 'in-person')),
                'start_date': request.form.get('start_date', ''),
                'end_date': request.form.get('end_date', ''),
                'location': request.form.get('location', '').strip(),
                'venue_name': request.form.get('venue_name', '').strip() or request.form.get('venue', '').strip(),
                'website': request.form.get('website', '').strip(),
                'image_url': request.form.get('image_url', '').strip(),
                'thumbnail_url': request.form.get('thumbnail_url', '').strip(),
                'hero_style': request.form.get('hero_style', 'background').strip(),
                'paper_submission_deadline': request.form.get('paper_submission_deadline', '').strip(),
                'camera_ready_deadline': request.form.get('camera_ready_deadline', '').strip(),
                'registration_deadline': request.form.get('registration_deadline', '').strip(),
                'timezone': conference['basic_info'].get('timezone', 'UTC')
            }
            
            # Handle direct file upload for cover image to Firebase Storage if provided
            image_file = request.files.get('image_file')
            if image_file and image_file.filename:
                try:
                    filename = secure_filename(f"{conference_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{image_file.filename}")
                    public_url = upload_conference_image_to_firebase(image_file, filename)
                    basic_info['image_url'] = public_url
                except Exception as upload_err:
                    print(f"Error uploading cover image to Firebase Storage: {upload_err}")
                    flash(f"Warning: Failed to upload image to Firebase Storage: {str(upload_err)}", 'warning')

            # Handle direct file upload for standalone card thumbnail image to Firebase Storage if provided
            thumbnail_file = request.files.get('thumbnail_file')
            if thumbnail_file and thumbnail_file.filename:
                try:
                    thumb_filename = secure_filename(f"thumb_{conference_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{thumbnail_file.filename}")
                    thumb_public_url = upload_conference_image_to_firebase(thumbnail_file, thumb_filename)
                    basic_info['thumbnail_url'] = thumb_public_url
                except Exception as upload_err:
                    print(f"Error uploading card thumbnail to Firebase Storage: {upload_err}")
                    flash(f"Warning: Failed to upload thumbnail to Firebase Storage: {str(upload_err)}", 'warning')

            # Validate required fields
            if not basic_info['name']:
                flash('Conference name is required.', 'error')
                return render_template('admin/edit_conference.html',
                                     conference=conference,
                                     conference_id=conference_id,
                                     site_design=get_site_design(),
                                     current_year=datetime.now().year)
            
            # Update basic info
            basic_info_ref = db.reference(f'conferences/{conference_id}/basic_info')
            basic_info_ref.update(basic_info)

            important_dates_ref = db.reference(f'conferences/{conference_id}/important_dates')
            important_dates_ref.update({
                'paper_submission_deadline': request.form.get('paper_submission_deadline', '').strip(),
                'camera_ready_deadline': request.form.get('camera_ready_deadline', '').strip(),
                'registration_deadline': request.form.get('registration_deadline', '').strip(),
            })

            programme_ref = db.reference(f'conferences/{conference_id}/programme')
            programme_val = (request.form.get('programme') or '').strip()
            if programme_val:
                programme_ref.set(programme_val)
            else:
                programme_ref.delete()

            # Update settings if provided
            if request.form.get('update_settings') == 'on':
                settings_data = {
                    'registration_enabled': request.form.get('registration_enabled') == 'on',
                    'paper_submission_enabled': request.form.get('paper_submission_enabled') == 'on',
                    'gallery_enabled': request.form.get('gallery_enabled') == 'on',
                    'email_notifications': request.form.get('email_notifications') == 'on',
                    'max_registrations': int(request.form.get('max_registrations', 1000)),
                    'max_paper_submissions': int(request.form.get('max_paper_submissions', 500))
                }
                
                settings_ref = db.reference(f'conferences/{conference_id}/settings')
                settings_ref.update(settings_data)
            
            # Update metadata
            metadata_ref = db.reference(f'conferences/{conference_id}/metadata')
            metadata_ref.update({
                'updated_at': datetime.now().isoformat(),
                'updated_by': current_user.email
            })
            
            flash(f'Conference "{basic_info["name"]}" updated successfully.', 'success')
            return redirect(url_for('admin_conference_details', conference_id=conference_id))
        
        # GET request - show edit form
        return render_template('admin/edit_conference.html',
                             conference=conference,
                             conference_id=conference_id,
                             site_design=get_site_design(),
                             current_year=datetime.now().year)
                             
    except Exception as e:
        print(f"Error editing conference: {e}")
        flash('Error editing conference.', 'error')
        return redirect(url_for('admin_conferences'))

@app.route('/admin/conferences/<conference_id>/regenerate-code', methods=['POST'])
@login_required
@admin_required
def regenerate_conference_code(conference_id):
    """Regenerate conference code"""
    try:
        # Get conference data
        conference = get_conference_data(conference_id)
        if not conference:
            return jsonify({'success': False, 'error': 'Conference not found'}), 404
        
        # Generate new code
        abbr = conference['basic_info'].get('abbreviation', 'CONF')
        year = conference['basic_info'].get('year', datetime.now().year)
        new_code = generate_conference_code(abbr, year)
        
        # Update conference code
        conference_ref = db.reference(f'conferences/{conference_id}')
        conference_ref.update({
            'conference_code': new_code,
            'code_generated_at': datetime.now().isoformat()
        })
        
        return jsonify({'success': True, 'conference_code': new_code})
        
    except Exception as e:
        print(f"Error regenerating conference code: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/conferences/<conference_id>/assign-registrations', methods=['GET', 'POST'])
@login_required
@admin_required
def assign_registrations_to_conference(conference_id):
    """Assign registrations to a specific conference"""
    try:
        # Get conference data
        conference = get_conference_data(conference_id)
        if not conference:
            flash('Conference not found.', 'error')
            return redirect(url_for('admin_conferences'))
        
        if request.method == 'POST':
            # Get selected registration IDs
            selected_registrations = request.form.getlist('selected_registrations')
            
            if not selected_registrations:
                flash('No registrations selected.', 'warning')
                return redirect(url_for('admin_conference_details', conference_id=conference_id))
            
            # Update registrations to assign them to this conference
            updated_count = 0
            for reg_id in selected_registrations:
                # Get the registration from main collection
                main_reg_ref = db.reference(f'registrations/{reg_id}')
                registration_data = main_reg_ref.get()
                
                if registration_data:
                    # Add assignment metadata
                    registration_data['conference_id'] = conference_id
                    registration_data['conference_name'] = conference['basic_info']['name']
                    registration_data['assigned_at'] = datetime.now().isoformat()
                    registration_data['assigned_by'] = current_user.email
                    
                    # Copy to conference-specific collection
                    conference_reg_ref = db.reference(f'conferences/{conference_id}/registrations/{reg_id}')
                    conference_reg_ref.set(registration_data)
                    
                    # Update main registration to mark as assigned
                    main_reg_ref.update({
                        'conference_id': conference_id,
                        'conference_name': conference['basic_info']['name'],
                        'assigned_at': datetime.now().isoformat(),
                        'assigned_by': current_user.email
                    })
                    
                    updated_count += 1
            
            flash(f'Successfully assigned {updated_count} registration(s) to {conference["basic_info"]["name"]}.', 'success')
            return redirect(url_for('admin_conference_details', conference_id=conference_id))
        
        # GET request - show available registrations
        # Get all registrations that are not assigned to any conference or assigned to this one
        registrations_ref = db.reference('registrations')
        all_registrations = registrations_ref.get() or {}
        
        # Get registrations already assigned to this conference
        conference_registrations_ref = db.reference(f'conferences/{conference_id}/registrations')
        conference_registrations = conference_registrations_ref.get() or {}
        
        # Filter registrations
        available_registrations = []
        assigned_registrations = []
        
        # Process main registrations (unassigned)
        for reg_id, reg_data in all_registrations.items():
            reg_data['_id'] = reg_id
            reg_data.setdefault('conference_id', None)
            reg_data.setdefault('full_name', '')
            reg_data.setdefault('email', '')
            reg_data.setdefault('institution', '')
            reg_data.setdefault('registration_type', '')
            reg_data.setdefault('payment_status', 'pending')
            
            # Only include if not assigned to any conference
            if reg_data.get('conference_id') is None:
                available_registrations.append(reg_data)
        
        # Process conference-specific registrations (assigned)
        for reg_id, reg_data in conference_registrations.items():
            reg_data['_id'] = reg_id
            reg_data.setdefault('conference_id', conference_id)
            reg_data.setdefault('full_name', '')
            reg_data.setdefault('email', '')
            reg_data.setdefault('institution', '')
            reg_data.setdefault('registration_type', '')
            reg_data.setdefault('payment_status', 'pending')
            
            assigned_registrations.append(reg_data)
        
        return render_template('admin/assign_registrations.html',
                             conference=conference,
                             conference_id=conference_id,
                             available_registrations=available_registrations,
                             assigned_registrations=assigned_registrations,
                             conferences=get_all_conferences(),
                             site_design=get_site_design())
                             
    except Exception as e:
        print(f"Error assigning registrations: {e}")
        flash('Error assigning registrations.', 'error')
        return redirect(url_for('admin_conference_details', conference_id=conference_id))

@app.route('/admin/conferences/<conference_id>/unassign-registration', methods=['POST'])
@login_required
@admin_required
def unassign_registration_from_conference(conference_id):
    """Unassign a registration from a conference"""
    try:
        registration_id = request.form.get('registration_id')
        if not registration_id:
            flash('Registration ID is required.', 'error')
            return redirect(url_for('assign_registrations_to_conference', conference_id=conference_id))
        
        # Remove conference assignment from registration
        registration_ref = db.reference(f'registrations/{registration_id}')
        registration_ref.update({
            'conference_id': None,
            'conference_name': None,
            'unassigned_at': datetime.now().isoformat(),
            'unassigned_by': current_user.email
        })
        
        # Remove from conference-specific collection
        conference_reg_ref = db.reference(f'conferences/{conference_id}/registrations/{registration_id}')
        conference_reg_ref.delete()
        
        flash('Registration unassigned successfully.', 'success')
        return redirect(url_for('assign_registrations_to_conference', conference_id=conference_id))
        
    except Exception as e:
        print(f"Error unassigning registration: {e}")
        flash('Error unassigning registration.', 'error')
        return redirect(url_for('assign_registrations_to_conference', conference_id=conference_id))

@app.route('/admin/conferences/<conference_id>/registrations/export')
@login_required
@admin_required
def export_conference_registrations(conference_id):
    """Export registrations for a specific conference"""
    try:
        # Get conference data
        conference = get_conference_data(conference_id)
        if not conference:
            flash('Conference not found.', 'error')
            return redirect(url_for('admin_conference_details', conference_id=conference_id))
        
        # Get registrations for this conference
        registrations_ref = db.reference(f'conferences/{conference_id}/registrations')
        registrations_data = registrations_ref.get() or {}
        
        # Create CSV content
        import csv
        import io
        
        output = io.StringIO()
        writer = csv.writer(output)
        
        # Write header
        writer.writerow([
            'Registration ID', 'Full Name', 'Email', 'Institution', 'Registration Type',
            'Payment Status', 'Total Amount', 'Registration Date', 'Conference'
        ])
        
        # Write data
        for reg_id, reg in registrations_data.items():
            writer.writerow([
                reg_id,
                reg.get('full_name', ''),
                reg.get('email', ''),
                reg.get('institution', ''),
                reg.get('registration_type', ''),
                reg.get('payment_status', ''),
                reg.get('total_amount', ''),
                reg.get('created_at', ''),
                conference['basic_info']['name']
            ])
        
        # Create response
        output.seek(0)
        response = make_response(output.getvalue())
        response.headers['Content-Type'] = 'text/csv'
        response.headers['Content-Disposition'] = f'attachment; filename="{conference["basic_info"]["name"]}_registrations.csv"'
        
        return response
        
    except Exception as e:
        print(f"Error exporting registrations: {e}")
        flash('Error exporting registrations.', 'error')
        return redirect(url_for('admin_conference_details', conference_id=conference_id))

# Update existing dashboard route to be conference-aware
@app.route('/dashboard')
@login_required
def dashboard():
    """Updated dashboard with multi-conference support"""
    try:
        user_registrations = {}
        user_submissions = {}
        
        # Get user's registrations from global registrations node
        all_registrations_ref = db.reference('registrations')
        all_registrations = all_registrations_ref.get() or {}
        
        # Filter registrations for current user
        for reg_id, registration in all_registrations.items():
            if registration and registration.get('user_id') == current_user.id:
                # Get conference details if available
                conference_id = registration.get('conference_id')
                if not conference_id:
                    continue
                if conference_id:
                    conference = get_conference_data(conference_id)
                    if conference:
                        registration['conference_details'] = {
                            'name': conference.get('basic_info', {}).get('name', 'Unknown'),
                            'year': conference.get('basic_info', {}).get('year', ''),
                            'status': conference.get('basic_info', {}).get('status', 'unknown')
                        }
                
                user_registrations[reg_id] = registration

        user_registrations = dict(sorted(
            user_registrations.items(),
            key=lambda item: (
                item[1].get('updated_at')
                or item[1].get('created_at')
                or item[1].get('submission_date')
                or ''
            ),
            reverse=True
        ))
        
        # Get user's legacy/global paper submissions
        all_submissions = db.reference('paper_submissions').get() or {}
        for sub_id, submission in all_submissions.items():
            if submission and submission.get('user_id') == current_user.id:
                user_submissions[f'legacy::{sub_id}'] = submission

        # Get user's conference submissions via user index
        indexed_submissions = db.reference(f'user_paper_submissions/{current_user.id}').get() or {}
        for index_id, indexed_submission in indexed_submissions.items():
            conference_id = indexed_submission.get('conference_id')
            paper_id = indexed_submission.get('paper_id')

            submission_data = None
            if conference_id and paper_id:
                submission_data = db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}').get()

            if not submission_data and paper_id:
                submission_data = db.reference(f'papers/{paper_id}').get()

            if submission_data:
                submission_data = dict(submission_data)
            else:
                submission_data = dict(indexed_submission)

            submission_data.setdefault('status', indexed_submission.get('status', 'pending'))
            submission_data.setdefault('submitted_at', indexed_submission.get('submitted_at', ''))
            submission_data.setdefault('paper_title', indexed_submission.get('paper_title', 'Untitled Paper'))
            submission_data.setdefault('conference_id', conference_id)
            submission_data.setdefault('conference_name', indexed_submission.get('conference_name', ''))
            submission_data.setdefault('paper_id', paper_id)
            submission_data.setdefault('registration_id', indexed_submission.get('registration_id'))
            submission_data.setdefault('is_deleted', indexed_submission.get('is_deleted', False))

            key = f'{conference_id or "global"}::{paper_id or index_id}'
            user_submissions[key] = submission_data

        def _is_truthy(value):
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return value != 0
            if isinstance(value, str):
                return value.strip().lower() in ['1', 'true', 'yes', 'y', 'on']
            return False

        for reg_id, registration in user_registrations.items():
            registration['payment_unlocked'] = _is_truthy(registration.get('payment_unlocked'))
            registration['needs_type_confirmation'] = (
                _is_truthy(registration.get('auto_created_from_paper', False))
                and (registration.get('payment_status') or '').lower() not in ['paid', 'payment_initiated']
            )
            
            # Enrich registration with associated submission details
            reg_id_str = str(reg_id)
            reg_subs = []
            for sub_key, sub in user_submissions.items():
                sub_reg_id = sub.get('registration_id')
                if sub_reg_id and str(sub_reg_id) == reg_id_str:
                    reg_subs.append(sub)
                elif not sub_reg_id and sub.get('conference_id') == registration.get('conference_id'):
                    reg_subs.append(sub)
            
            # Sort submissions by submission date (newest first)
            reg_subs = sorted(reg_subs, key=lambda s: s.get('submitted_at') or '', reverse=True)
            registration['associated_submissions'] = reg_subs
            
            if reg_subs:
                latest_sub = reg_subs[0]
                registration['latest_submission'] = latest_sub
                registration['has_submission'] = True
                registration['submission_status'] = (latest_sub.get('status') or 'pending').lower()
                registration['has_full_paper'] = bool(latest_sub.get('full_paper_submitted_at'))
                registration['full_paper_submitted_at'] = latest_sub.get('full_paper_submitted_at')
            else:
                registration['has_submission'] = False
                registration['submission_status'] = 'not_submitted'
                registration['has_full_paper'] = False
                registration['full_paper_submitted_at'] = None


        # Collect Session Chair invitations / roles for current user
        session_chair_invitations = []
        seen_sc = set()
        for sub_key, sub in user_submissions.items():
            sub_status = (sub.get('status') or '').lower()
            if sub_status in ['accepted', 'approved']:
                cid = sub.get('conference_id')
                pid = sub.get('paper_id') or sub_key.split('::')[-1]
                
                sc_key = f"{cid}_{current_user.id}"
                if sc_key in seen_sc:
                    continue
                seen_sc.add(sc_key)
                
                sc_status = sub.get('session_chair_status') or 'invited'
                
                sc_details = {}
                if cid:
                    sc_db = db.reference(f'conferences/{cid}/session_chairs/{current_user.id}').get()
                    if sc_db and isinstance(sc_db, dict):
                        sc_details = sc_db
                        sc_status = sc_db.get('status', sc_status)
                        
                conf_data = get_conference_data(cid) if cid else None
                conf_name = conf_data.get('basic_info', {}).get('name', 'Conference') if conf_data else sub.get('conference_name', 'Conference')
                
                session_chair_invitations.append({
                    'conference_id': cid,
                    'paper_id': pid,
                    'paper_title': sub.get('paper_title') or sub.get('title') or 'Accepted Paper',
                    'conference_name': conf_name,
                    'status': sc_status,
                    'salutation': sc_details.get('salutation', ''),
                    'institution': sc_details.get('institution', getattr(current_user, 'institution', '') or ''),
                    'department': sc_details.get('department', getattr(current_user, 'department', '') or ''),
                    'expertise_areas': sc_details.get('expertise_areas', ''),
                    'bio': sc_details.get('bio', ''),
                    'linkedin_url': sc_details.get('linkedin_url', '')
                })

        approved_count = sum(
            1
            for registration in user_registrations.values()
            if registration.get('payment_unlocked')
            or (registration.get('payment_status') or '').lower() in ['approved', 'paid']
        )
        pending_count = sum(
            1
            for registration in user_registrations.values()
            if (registration.get('payment_status') or '').lower() == 'pending'
            and not registration.get('payment_unlocked')
        )
        
        return render_template('user/dashboard.html',
                             registrations=user_registrations,
                             submissions=user_submissions,
                             session_chair_invitations=session_chair_invitations,
                             approved_count=approved_count,
                             pending_count=pending_count,
                             site_design=get_site_design())
                             
    except Exception as e:
        print(f"Error loading dashboard: {e}")
        import traceback
        traceback.print_exc()
        flash('Error loading dashboard.', 'error')
        return render_template('user/dashboard.html',
                             registrations={},
                             submissions={},
                             session_chair_invitations=[],
                             approved_count=0,
                             pending_count=0,
                             site_design=get_site_design())

@app.route('/session-chair/respond', methods=['POST'])
@login_required
def respond_session_chair():
    """Handle author 1-click opt-in or decline for Session Chair invitation"""
    try:
        conference_id = request.form.get('conference_id', '').strip()
        paper_id = request.form.get('paper_id', '').strip()
        response_action = request.form.get('response', '').strip().lower()

        if not conference_id or not response_action or response_action not in ['apply', 'accepted', 'pending_approval', 'declined']:
            flash('Invalid Session Chair response submission.', 'error')
            return redirect(request.referrer or url_for('dashboard'))

        updated_at = datetime.now().isoformat()

        if response_action == 'declined':
            status_val = 'declined'
            session_chair_data = {
                'user_id': current_user.id,
                'user_name': getattr(current_user, 'full_name', '') or current_user.email,
                'user_email': current_user.email,
                'paper_id': paper_id,
                'conference_id': conference_id,
                'status': status_val,
                'updated_at': updated_at
            }
            flash('Your response declining the Session Chair role has been recorded.', 'info')
        else:
            status_val = 'pending_approval'
            session_chair_data = {
                'user_id': current_user.id,
                'user_name': getattr(current_user, 'full_name', '') or current_user.email,
                'user_email': current_user.email,
                'institution': getattr(current_user, 'institution', '') or '',
                'department': getattr(current_user, 'department', '') or '',
                'paper_id': paper_id,
                'conference_id': conference_id,
                'status': status_val,
                'applied_at': updated_at,
                'updated_at': updated_at
            }
            flash('Thank you for agreeing! Your request to serve as a Session Chair has been submitted and is pending admin approval.', 'success')

        # Save in Firebase
        db.reference(f'conferences/{conference_id}/session_chairs/{current_user.id}').update(session_chair_data)

        if paper_id:
            db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}').update({
                'session_chair_status': status_val
            })
            db.reference(f'user_paper_submissions/{current_user.id}/{paper_id}').update({
                'session_chair_status': status_val
            })

    except Exception as e:
        print(f"Error saving Session Chair response: {e}")
        flash('An error occurred while saving your response.', 'error')

    return redirect(request.referrer or url_for('dashboard'))

@app.route('/admin/conferences/<conference_id>/session-chairs/<user_id>/status', methods=['POST'])
@login_required
@admin_required
def admin_update_session_chair_status(conference_id, user_id):
    """Admin endpoint to approve or reject a Session Chair application"""
    try:
        new_status = request.form.get('status', '').strip().lower()
        if new_status not in ['approved', 'rejected', 'pending_approval', 'declined']:
            flash('Invalid Session Chair status.', 'error')
            return redirect(url_for('admin_conference_details', conference_id=conference_id))

        sc_ref = db.reference(f'conferences/{conference_id}/session_chairs/{user_id}')
        sc_data = sc_ref.get() or {}
        if not sc_data:
            flash('Session Chair application record not found.', 'error')
            return redirect(url_for('admin_conference_details', conference_id=conference_id))

        sc_data['status'] = new_status
        sc_data['reviewed_at'] = datetime.now().isoformat()
        sc_data['reviewed_by'] = current_user.email
        sc_ref.update(sc_data)

        # Update paper node if paper_id exists
        paper_id = sc_data.get('paper_id')
        if paper_id:
            db.reference(f'conferences/{conference_id}/paper_submissions/{paper_id}').update({
                'session_chair_status': new_status
            })
            db.reference(f'user_paper_submissions/{user_id}/{paper_id}').update({
                'session_chair_status': new_status
            })

        user_name = sc_data.get('user_name') or user_id
        if new_status == 'approved':
            flash(f'Successfully APPROVED {user_name} as a Session Chair for this conference.', 'success')
        elif new_status == 'rejected':
            flash(f'Session Chair application for {user_name} has been rejected.', 'info')
        else:
            flash(f'Session Chair status updated to {new_status}.', 'info')

    except Exception as e:
        print(f"Error updating Session Chair status: {e}")
        flash('An error occurred while updating Session Chair status.', 'error')

    return redirect(url_for('admin_conference_details', conference_id=conference_id))

@app.route('/admin/conference-proceedings', methods=['GET'])
@login_required
@admin_required
def admin_conference_proceedings():
    """Admin page for managing conference proceedings content"""
    try:
        # Get content from Firebase
        content_ref = db.reference('conference_proceedings_content')
        content = content_ref.get() or {}
        
        return render_template('admin/conference_proceedings.html',
                             content=content,
                             site_design=get_site_design())
    except Exception as e:
        print(f"Error loading conference proceedings admin: {e}")
        flash('Error loading conference proceedings management.', 'error')
        return render_template('admin/conference_proceedings.html',
                             content={},
                             site_design=get_site_design())

@app.route('/admin/conference-proceedings/content', methods=['POST'])
@login_required
@admin_required
def admin_conference_proceedings_content():
    """Save conference proceedings content"""
    try:
        content_data = {
            'page_title': request.form.get('page_title', 'Conference Proceedings'),
            'page_subtitle': request.form.get('page_subtitle', 'Manuscript templates and guidelines for conference paper submission'),
            'hero_description': request.form.get('hero_description', ''),
            'important_notice_title': request.form.get('important_notice_title', 'Important Notice'),
            'important_notice_content': request.form.get('important_notice_content', ''),
            'important_notice_warning': request.form.get('important_notice_warning', ''),
            'notes_section_title': request.form.get('notes_section_title', 'Important Notes'),
            'note_organizers_title': request.form.get('note_organizers_title', 'For Conference Organizers'),
            'note_organizers_content': request.form.get('note_organizers_content', ''),
            'note_linking_title': request.form.get('note_linking_title', 'Linking Guidelines'),
            'note_linking_content': request.form.get('note_linking_content', ''),
            'note_acknowledgement_title': request.form.get('note_acknowledgement_title', 'Template Acknowledgement'),
            'note_acknowledgement_content': request.form.get('note_acknowledgement_content', ''),
            'empty_state_title': request.form.get('empty_state_title', 'No Templates Available'),
            'empty_state_message': request.form.get('empty_state_message', ''),
            'updated_at': datetime.now().isoformat(),
            'updated_by': current_user.email
        }
        
        # Save to Firebase
        content_ref = db.reference('conference_proceedings_content')
        content_ref.set(content_data)
        
        flash('Conference proceedings content updated successfully!', 'success')
        return redirect(url_for('admin_conference_proceedings'))
        
    except Exception as e:
        print(f"Error saving conference proceedings content: {e}")
        flash('Error saving content changes.', 'error')
        return redirect(url_for('admin_conference_proceedings'))



def get_submission_notification_emails():
    """Get list of email addresses that receive submission notifications."""
    try:
        ref = db.reference('admin_submission_notification_emails')
        data = ref.get() or {}
        emails = data.get('emails') or []
        return [e.strip() for e in emails if e and isinstance(e, str) and '@' in str(e).strip()]
    except Exception as e:
        print(f"Error loading submission notification emails: {e}")
        return []


@app.route('/admin/submission-notification-emails', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_submission_notification_emails():
    """Admin page to manage emails that receive paper submission notifications."""
    try:
        if request.method == 'POST':
            raw = request.form.getlist('notification_emails[]')
            emails = [e.strip() for e in raw if e and isinstance(e, str) and '@' in e.strip()]
            now_iso = datetime.now().isoformat()
            ref = db.reference('admin_submission_notification_emails')
            ref.set({
                'emails': emails,
                'updated_at': now_iso,
                'updated_by': current_user.email
            })
            flash('Submission notification emails saved successfully.', 'success')
            return redirect(url_for('admin_submission_notification_emails'))

        ref = db.reference('admin_submission_notification_emails')
        data = ref.get() or {}
        emails = data.get('emails') or []
        return render_template(
            'admin/submission_notification_emails.html',
            emails=emails,
            updated_at=data.get('updated_at'),
            updated_by=data.get('updated_by'),
            site_design=get_site_design()
        )
    except Exception as e:
        flash(f'Error: {str(e)}', 'error')
        return redirect(url_for('admin_dashboard'))


@app.route('/admin/paper-submission-settings', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_paper_submission_settings():
    try:
        if request.method == 'POST':
            # Build research areas list
            research_areas = []
            areas = request.form.getlist('research_areas[]')
            area_labels = request.form.getlist('research_area_labels[]')
            for i, area in enumerate(areas):
                if area and i < len(area_labels) and area_labels[i]:
                    research_areas.append({
                        'value': area,
                        'label': area_labels[i]
                    })
            
            # Build presentation types list
            presentation_types = []
            types = request.form.getlist('presentation_types[]')
            type_labels = request.form.getlist('presentation_type_labels[]')
            for i, ptype in enumerate(types):
                if ptype and i < len(type_labels) and type_labels[i]:
                    presentation_types.append({
                        'value': ptype,
                        'label': type_labels[i]
                    })
            
            # Get allowed file types
            allowed_file_types = request.form.getlist('allowed_file_types')
            if not allowed_file_types:
                allowed_file_types = ['pdf']  # Default to PDF
            
            # Build settings object
            paper_settings = {
                'page': {
                    'title': request.form.get('page_title', 'Submit Your Paper'),
                    'description': request.form.get('page_description', 'Please fill out the form below to submit your paper for review.')
                },
                'files': {
                    'max_size_mb': int(request.form.get('max_file_size', 10)),
                    'allowed_types': allowed_file_types
                },
                'fields': {
                    'title': {
                        'enabled': True,
                        'required': True
                    },
                    'abstract': {
                        'enabled': True,
                        'required': True,
                        'min_words': int(request.form.get('abstract_min_words', 100)),
                        'max_words': int(request.form.get('abstract_max_words', 500))
                    },
                    'keywords': {
                        'enabled': True,
                        'required': True
                    },
                    'research_areas': research_areas,
                    'presentation_types': presentation_types
                },
                'authors': {
                    'max_count': int(request.form.get('max_authors', 10)),
                    'require_institution': request.form.get('require_institution') == 'on',
                    'require_orcid': request.form.get('require_orcid') == 'on',
                    'require_biography': request.form.get('require_biography') == 'on'
                },
                'security': {
                    'enable_recaptcha': request.form.get('enable_recaptcha') == 'on',
                    'enable_plagiarism_check': request.form.get('enable_plagiarism_check') == 'on'
                },
                'deadlines': {
                    'submission': request.form.get('submission_deadline', ''),
                    'allow_late': request.form.get('allow_late_submissions') == 'on'
                },
                'notifications': {
                    'notify_admin': request.form.get('notify_admin') == 'on',
                    'send_confirmation': request.form.get('send_confirmation') == 'on',
                    'admin_email': request.form.get('admin_email', '')
                },
                'updated_at': datetime.now().isoformat(),
                'updated_by': current_user.email
            }
            
            # Save to Firebase
            settings_ref = db.reference('paper_submission_settings')
            settings_ref.set(paper_settings)
            
            flash('Paper submission settings updated successfully!', 'success')
            return redirect(url_for('admin_paper_submission_settings'))
        
        # GET request - load current settings
        settings_ref = db.reference('paper_submission_settings')
        settings = settings_ref.get()
        
        return render_template('admin/paper_submission_settings.html', 
                             settings=settings,
                             site_design=get_site_design())
    except Exception as e:
        flash(f'Error managing paper submission settings: {str(e)}', 'error')
        return redirect(url_for('admin_dashboard'))

# Add these helper functions near the top of the file (after imports)

def get_firebase_storage_bucket():
    """
    Get Firebase Storage bucket instance safely in both local and production environments.
    Uses firebase_admin.storage credentials, with fallbacks for environment variables and service key file.
    """
    bucket_name = 'giir-66ae6.firebasestorage.app'
    try:
        b = storage.bucket(bucket_name)
        if b:
            return b
    except Exception as e:
        print(f"storage.bucket() default lookup note: {e}")

    try:
        if os.environ.get('FIREBASE_CREDENTIALS'):
            cred_dict = json.loads(os.environ['FIREBASE_CREDENTIALS'])
            client = gcs_storage.Client.from_service_account_info(cred_dict)
            return client.bucket(bucket_name)
        elif os.environ.get('GOOGLE_APPLICATION_CREDENTIALS'):
            client = gcs_storage.Client.from_service_account_json(os.environ['GOOGLE_APPLICATION_CREDENTIALS'])
            return client.bucket(bucket_name)
        elif os.environ.get('FIREBASE_SERVICE_ACCOUNT_PATH'):
            client = gcs_storage.Client.from_service_account_json(os.environ['FIREBASE_SERVICE_ACCOUNT_PATH'])
            return client.bucket(bucket_name)
        elif os.path.exists('serviceAccountKey.json'):
            client = gcs_storage.Client.from_service_account_json('serviceAccountKey.json')
            return client.bucket(bucket_name)
        else:
            client = gcs_storage.Client()
            return client.bucket(bucket_name)
    except Exception as err:
        print(f"Error getting Firebase Storage bucket: {err}")
        raise

def upload_guideline_file_and_get_url(file, filename):
    """Upload guideline files to Firebase Storage and return public URL"""
    try:
        bucket = get_firebase_storage_bucket()
        blob = bucket.blob(f'guidelines/{filename}')
        blob.upload_from_file(file, content_type=file.mimetype if hasattr(file, 'mimetype') else getattr(file, 'content_type', 'application/pdf'))
        blob.make_public()
        return blob.public_url
    except Exception as e:
        print(f"Error uploading guideline file: {str(e)}")
        raise

def upload_speaker_image_to_firebase(file, filename):
    """Upload speaker image to Firebase Storage and return public URL"""
    try:
        bucket = get_firebase_storage_bucket()
        blob = bucket.blob(f'speakers/{filename}')

        # Compress image if needed
        img_data = compress_image(file, max_size_kb=500)

        # Upload the compressed image data
        content_type = getattr(file, 'content_type', getattr(file, 'mimetype', 'image/jpeg')) or 'image/jpeg'
        blob.upload_from_string(img_data, content_type=content_type)
        blob.make_public()
        return blob.public_url
    except Exception as e:
        print(f"Error uploading speaker image: {str(e)}")
        raise

def upload_conference_image_to_firebase(file, filename):
    """Upload conference cover image to Firebase Storage under conferences/ and return public URL"""
    try:
        bucket = get_firebase_storage_bucket()
        blob = bucket.blob(f'conferences/{filename}')
        content_type = getattr(file, 'content_type', getattr(file, 'mimetype', 'image/jpeg')) or 'image/jpeg'
        file.seek(0)
        blob.upload_from_file(file, content_type=content_type)
        blob.make_public()
        return blob.public_url
    except Exception as e:
        print(f"Error uploading conference image to Firebase Storage: {str(e)}")
        raise



def get_conference_data(conference_id):
    """
    Get conference data by ID from Firebase or About Content

    Args:
        conference_id: Conference ID (can be synthetic ID from About Content)

    Returns:
        dict: Conference data or None
    """
    try:
        # Try to get from explicit conferences first
        conferences = get_all_conferences()
        if conference_id in conferences:
            return conferences[conference_id]

        # Try resolving from Admin About Content synthetic entries
        return _get_about_content_conference(conference_id)
    except Exception as e:
        print(f"Error getting conference data: {e}")
        return None

def generate_conference_code(conference_abbr, year):
    """
    Generate a unique conference code for a conference

    Args:
        conference_abbr: Conference abbreviation (e.g., 'ETL', 'STM', 'TBME', 'SAT')
        year: Conference year

    Returns:
        str: Unique conference code
    """
    import random
    import string

    # Generate 8-character alphanumeric unique ID
    unique_id = ''.join(random.choices(string.ascii_uppercase + string.digits, k=8))

    return f"CONF-{year}-{conference_abbr}-{unique_id}"

def create_conference_with_code(conference_data):
    """
    Create a new conference with an auto-generated unique code

    Args:
        conference_data: Conference data dictionary

    Returns:
        dict: {'conference_id': str, 'conference_code': str, 'success': bool}
    """
    try:
        # Generate conference code from abbreviation and year
        abbr = conference_data.get('basic_info', {}).get('abbreviation', 'CONF')
        year = conference_data.get('basic_info', {}).get('year', datetime.now().year)
        conference_code = generate_conference_code(abbr, year)

        # Add conference code to the data
        conference_data['conference_code'] = conference_code
        conference_data['code_generated_at'] = datetime.now().isoformat()

        # Save to Firebase
        conferences_ref = db.reference('conferences')
        new_conference_ref = conferences_ref.push(conference_data)

        return {
            'conference_id': new_conference_ref.key,
            'conference_code': conference_code,
            'success': True
        }
    except Exception as e:
        print(f"Error creating conference with code: {e}")
        return {
            'success': False,
            'error': str(e)
        }

def update_conference_code(conference_id, new_abbreviation=None):
    """
    Update or regenerate conference code for an existing conference

    Args:
        conference_id: Conference ID
        new_abbreviation: Optional new abbreviation

    Returns:
        dict: {'conference_code': str, 'success': bool}
    """
    try:
        conference = get_conference_data(conference_id)
        if not conference:
            return {'success': False, 'error': 'Conference not found'}

        # Get abbreviation (use new one if provided, otherwise from existing data)
        abbr = new_abbreviation or conference.get('basic_info', {}).get('abbreviation', 'CONF')
        year = conference.get('basic_info', {}).get('year', datetime.now().year)

        # Generate new conference code
        conference_code = generate_conference_code(abbr, year)

        # Update in Firebase
        conference_ref = db.reference(f'conferences/{conference_id}')
        conference_ref.update({
            'conference_code': conference_code,
            'code_generated_at': datetime.now().isoformat()
        })

        return {
            'conference_code': conference_code,
            'success': True
        }
    except Exception as e:
        print(f"Error updating conference code: {e}")
        return {'success': False, 'error': str(e)}

@app.route('/admin/conference-codes', methods=['GET'])
@login_required
@admin_required
def admin_conference_codes():
    """Admin interface for managing conference codes"""
    try:
        # Get all conferences with their codes
        conferences = get_all_conferences()
        conferences_with_codes = {}

        for conference_id, conference_data in conferences.items():
            conference_data_with_code = conference_data.copy()
            conference_data_with_code['id'] = conference_id
            conferences_with_codes[conference_id] = conference_data_with_code

        return render_template('admin/conference_codes.html',
                             conferences=conferences_with_codes,
                             site_design=get_site_design())
    except Exception as e:
        flash(f'Error loading conference codes: {str(e)}', 'error')
        return redirect(url_for('admin_dashboard'))

@app.route('/admin/conference-codes/generate/<conference_id>', methods=['POST'])
@login_required
@admin_required
def admin_generate_new_conference_code(conference_id):
    """Generate a new conference code for an existing conference from admin codes page"""
    try:
        # Get conference data
        conference = get_conference_data(conference_id)
        if not conference:
            return jsonify({'success': False, 'error': 'Conference not found'}), 404

        # Get new abbreviation from form if provided
        new_abbreviation = request.form.get('abbreviation')

        # Generate new code
        result = update_conference_code(conference_id, new_abbreviation)

        if result['success']:
            flash(f'Conference code updated successfully: {result["conference_code"]}', 'success')
        else:
            flash(f'Error generating conference code: {result.get("error", "Unknown error")}', 'error')

        return redirect(url_for('admin_conference_codes'))

    except Exception as e:
        flash(f'Error generating conference code: {str(e)}', 'error')
        return redirect(url_for('admin_conference_codes'))

@app.route('/admin/conference-codes/validate', methods=['POST'])
@login_required
@admin_required
def validate_conference_code():
    """Validate a conference code"""
    try:
        code = request.form.get('conference_code')
        if not code:
            return jsonify({'valid': False, 'error': 'No code provided'}), 400

        result = validate_conference_code(code)

        return jsonify(result)

    except Exception as e:
        return jsonify({'valid': False, 'error': str(e)}), 500

@app.route('/conference-by-code/<conference_code>')
def get_conference_by_code_route(conference_code):
    """Get conference details by unique conference code (public endpoint)"""
    try:
        result = get_conference_by_code(conference_code)

        if result:
            return redirect(url_for('conference_details', conference_id=result['conference_id']))
        else:
            flash('Invalid conference code.', 'error')
            return redirect(url_for('conference_discover'))

    except Exception as e:
        flash(f'Error retrieving conference: {str(e)}', 'error')
        return redirect(url_for('conference_discover'))

# =============================================================================
# GUEST SPEAKER APPLICATION ROUTES
# =============================================================================

@app.route('/guest-speaker-application', methods=['GET', 'POST'])
@login_required
def guest_speaker_application():
    """User-facing guest speaker application form"""
    if request.method == 'GET':
        # Get all conferences for the dropdown
        conferences = get_all_conferences()
        return render_template('user/guest_speaker_application.html',
                             conferences=conferences,
                             site_design=get_site_design())

    try:
        # Get form data
        application_data = {
            'full_name': request.form.get('full_name', '').strip(),
            'email': request.form.get('email', '').strip(),
            'phone': request.form.get('phone', '').strip(),
            'title': request.form.get('title', '').strip(),
            'organization': request.form.get('organization', '').strip(),
            'bio': request.form.get('bio', '').strip(),
            'research_interests': request.form.get('research_interests', '').strip(),
            'previous_speaking': request.form.get('previous_speaking', '').strip(),
            'available_dates': request.form.get('available_dates', '').strip(),
            'preferred_topics': [t.strip() for t in request.form.get('preferred_topics', '').split(',') if t.strip()],
            'linkedin_profile': request.form.get('linkedin_profile', '').strip(),
            'website': request.form.get('website', '').strip(),
            'preferred_conference': request.form.get('preferred_conference', '').strip(),
            'status': 'pending',
            'submitted_at': datetime.now().isoformat(),
            'submitted_by': current_user.email,
            'user_id': current_user.id,
            'updated_at': datetime.now().isoformat()
        }

        # Add conference details if a conference was selected
        if application_data['preferred_conference']:
            conferences = get_all_conferences()
            if application_data['preferred_conference'] in conferences:
                conference = conferences[application_data['preferred_conference']]
                basic_info = conference.get('basic_info', {})
                application_data.update({
                    'conference_name': basic_info.get('name', ''),
                    'conference_date': basic_info.get('date', ''),
                    'conference_location': basic_info.get('location', ''),
                    'conference_year': basic_info.get('year', '')
                })

        # Validate required fields
        required_fields = ['full_name', 'email', 'title', 'organization', 'bio']
        for field in required_fields:
            if not application_data.get(field):
                flash(f'Field "{field}" is required.', 'error')
                return render_template('user/guest_speaker_application.html',
                                     site_design=get_site_design())

        # Handle Profile Image / Photo upload
        if 'profile_image' in request.files:
            photo_file = request.files['profile_image']
            if photo_file and photo_file.filename and allowed_image_file(photo_file.filename):
                try:
                    original_filename = secure_filename(photo_file.filename)
                    ext = os.path.splitext(original_filename)[1].lower()
                    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                    unique_id = str(uuid.uuid4())[:8]
                    unique_filename = f"speaker_{timestamp}_{unique_id}{ext}"

                    public_url = upload_speaker_image_to_firebase(photo_file, unique_filename)
                    application_data['profile_image'] = public_url
                except Exception as e:
                    print(f"Error uploading profile image: {str(e)}")

        # Handle CV/Resume upload
        if 'cv_file' in request.files:
            file = request.files['cv_file']
            if file and file.filename:
                try:
                    # Generate unique filename
                    original_filename = secure_filename(file.filename)
                    ext = os.path.splitext(original_filename)[1].lower()
                    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                    unique_id = str(uuid.uuid4())[:8]
                    unique_filename = f"cv_{timestamp}_{unique_id}{ext}"

                    # Upload to Firebase Storage
                    bucket = get_firebase_storage_bucket()

                    blob = bucket.blob(f'guest_speaker_cvs/{unique_filename}')
                    content_type = getattr(file, 'content_type', getattr(file, 'mimetype', 'application/pdf')) or 'application/pdf'
                    blob.upload_from_file(file, content_type=content_type)
                    blob.make_public()

                    application_data['cv_url'] = blob.public_url
                    application_data['cv_filename'] = original_filename

                except Exception as e:
                    print(f"Error uploading CV: {str(e)}")
                    flash('Error uploading CV file. Please try again.', 'error')
                    return render_template('user/guest_speaker_application.html',
                                         site_design=get_site_design())

        # Save application to Firebase
        applications_ref = db.reference('guest_speaker_applications')
        new_application = applications_ref.push(application_data)

        # Send confirmation email
        try:
            send_guest_speaker_confirmation_email(
                application_data['email'],
                application_data['full_name'],
                new_application.key
            )
        except Exception as e:
            print(f"Error sending confirmation email: {e}")

        flash('Your guest speaker application has been submitted successfully! You will receive a confirmation email shortly.', 'success')
        return redirect(url_for('dashboard'))

    except Exception as e:
        print(f"Error processing guest speaker application: {e}")
        flash('Error processing application. Please try again.', 'error')
        return render_template('user/guest_speaker_application.html',
                             site_design=get_site_design())

@app.route('/admin/guest-speaker-applications')
@login_required
@admin_required
def admin_guest_speaker_applications():
    """Admin interface to view guest speaker applications"""
    try:
        # Get all applications from Firebase
        applications_ref = db.reference('guest_speaker_applications')
        applications = applications_ref.get() or {}

        # Sort by submission date (newest first)
        sorted_applications = dict(sorted(
            applications.items(),
            key=lambda x: x[1].get('submitted_at', ''),
            reverse=True
        ))

        return render_template(
            'admin/guest_speaker_applications.html',
            applications=sorted_applications,
            site_design=get_site_design()
        )
    except Exception as e:
        print(f"Error loading guest speaker applications: {e}")
        flash(f'Error loading applications: {str(e)}', 'error')
        return render_template(
            'admin/guest_speaker_applications.html',
            applications={},
            site_design=get_site_design()
        )

@app.route('/admin/guest-speaker-applications/<application_id>')
@login_required
@admin_required
def get_guest_speaker_application(application_id):
    """Get detailed view of a guest speaker application"""
    try:
        application_ref = db.reference(f'guest_speaker_applications/{application_id}')
        application = application_ref.get()

        if not application:
            return jsonify({'error': 'Application not found'}), 404

        return jsonify(application)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/admin/guest-speaker-applications/<application_id>/status', methods=['POST'])
@login_required
@admin_required
def update_guest_speaker_status(application_id):
    """Update guest speaker application status (approve/reject)"""
    try:
        data = request.get_json()
        new_status = data.get('status')
        admin_notes = data.get('admin_notes', '')

        if new_status not in ['approved', 'rejected', 'under_review']:
            return jsonify({'success': False, 'error': 'Invalid status'}), 400

        # Get application data
        application_ref = db.reference(f'guest_speaker_applications/{application_id}')
        application = application_ref.get()

        if not application:
            return jsonify({'success': False, 'error': 'Application not found'}), 404

        # Update application status
        update_data = {
            'status': new_status,
            'admin_notes': admin_notes,
            'reviewed_at': datetime.now().isoformat(),
            'reviewed_by': current_user.email,
            'updated_at': datetime.now().isoformat()
        }

        application_ref.update(update_data)

        # If approved, optionally create a speaker entry
        if new_status == 'approved':
            try:
                # Create speaker entry from application data
                speaker_data = {
                    'name': application.get('full_name'),
                    'title': application.get('title'),
                    'organization': application.get('organization'),
                    'bio': application.get('bio'),
                    'status': 'current',
                    'created_at': datetime.now().isoformat(),
                    'updated_at': datetime.now().isoformat(),
                    'application_id': application_id
                }

                # Add profile image if available
                if application.get('profile_image'):
                    speaker_data['profile_image'] = application.get('profile_image')

                # Add research interests if available
                if application.get('research_interests'):
                    speaker_data['research_interests'] = application.get('research_interests')

                # Add LinkedIn profile if available
                if application.get('linkedin_profile'):
                    speaker_data['linkedin_profile'] = application.get('linkedin_profile')

                # Add website if available
                if application.get('website'):
                    speaker_data['website'] = application.get('website')

                # Save speaker to Firebase
                speakers_ref = db.reference('speakers')
                speakers_ref.push(speaker_data)

                # Add speaker_created flag to application
                application_ref.update({'speaker_created': True})

            except Exception as e:
                print(f"Error creating speaker from approved application: {e}")

        # Send notification email to applicant
        try:
            if new_status == 'approved':
                send_guest_speaker_approval_email(
                    application.get('email'),
                    application.get('full_name'),
                    admin_notes
                )
            elif new_status == 'rejected':
                send_guest_speaker_rejection_email(
                    application.get('email'),
                    application.get('full_name'),
                    admin_notes
                )
        except Exception as e:
            print(f"Error sending notification email: {e}")

        return jsonify({'success': True})

    except Exception as e:
        print(f"Error updating guest speaker status: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/guest-speaker-applications/<application_id>/upload-photo', methods=['POST'])
@login_required
@admin_required
def upload_guest_speaker_photo(application_id):
    """Upload or update profile photo for a guest speaker application"""
    try:
        if 'profile_image' not in request.files:
            return jsonify({'success': False, 'error': 'No image file uploaded'}), 400

        file = request.files['profile_image']
        if not file or not file.filename:
            return jsonify({'success': False, 'error': 'No selected image file'}), 400

        if not allowed_image_file(file.filename):
            return jsonify({'success': False, 'error': 'Invalid image type. Please upload a JPG or PNG.'}), 400

        original_filename = secure_filename(file.filename)
        ext = os.path.splitext(original_filename)[1].lower()
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        unique_id = str(uuid.uuid4())[:8]
        unique_filename = f"speaker_{timestamp}_{unique_id}{ext}"

        # Upload image to Firebase Storage
        public_url = upload_speaker_image_to_firebase(file, unique_filename)

        # Update application in Firebase Realtime DB
        application_ref = db.reference(f'guest_speaker_applications/{application_id}')
        application_ref.update({
            'profile_image': public_url,
            'updated_at': datetime.now().isoformat()
        })

        return jsonify({'success': True, 'profile_image': public_url})

    except Exception as e:
        print(f"Error uploading guest speaker photo: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/admin/guest-speaker-applications/<application_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_guest_speaker_application(application_id):
    """Delete a guest speaker application"""
    try:
        application_ref = db.reference(f'guest_speaker_applications/{application_id}')
        application = application_ref.get()

        if not application:
            return jsonify({'success': False, 'error': 'Application not found'}), 404

        # Delete profile image if exists
        if application.get('profile_image'):
            try:
                image_url = application['profile_image']
                if 'firebasestorage.app' in image_url or 'storage.googleapis.com' in image_url:
                    bucket = get_firebase_storage_bucket()
                    filename = None
                    if 'speakers%2F' in image_url:
                        filename = image_url.split('speakers%2F')[1].split('?')[0]
                    elif '/speakers/' in image_url:
                        filename = image_url.split('/speakers/')[1].split('?')[0]

                    if filename:
                        blob = bucket.blob(f'speakers/{filename}')
                        if blob.exists():
                            blob.delete()
            except Exception as e:
                print(f"Error deleting profile image: {str(e)}")

        # Delete CV file if exists
        if application.get('cv_url'):
            try:
                cv_url = application['cv_url']
                if 'firebasestorage.app' in cv_url or 'storage.googleapis.com' in cv_url:
                    bucket = get_firebase_storage_bucket()
                    filename = None
                    if 'guest_speaker_cvs%2F' in cv_url:
                        filename = cv_url.split('guest_speaker_cvs%2F')[1].split('?')[0]
                    elif '/guest_speaker_cvs/' in cv_url:
                        filename = cv_url.split('/guest_speaker_cvs/')[1].split('?')[0]

                    if filename:
                        blob = bucket.blob(f'guest_speaker_cvs/{filename}')
                        if blob.exists():
                            blob.delete()
                            print(f"Successfully deleted CV file: {filename}")
            except Exception as e:
                print(f"Error deleting CV file: {str(e)}")

        # Delete application from Firebase
        application_ref.delete()

        return jsonify({'success': True})

    except Exception as e:
        print(f"Error deleting guest speaker application: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

def send_guest_speaker_confirmation_email(email, full_name, application_id):
    """Send confirmation email for guest speaker application"""
    try:
        subject = "Guest Speaker Application Confirmation"
        body = f"""
Dear {full_name},

Thank you for your interest in becoming a guest speaker at our conference!

Your application (ID: {application_id}) has been received and is currently under review by our organising committee.

We will contact you within 2-3 weeks regarding the status of your application. If you have any questions in the meantime, please don't hesitate to contact us.

Thanks & regards,
Global Conferences
"""

        # Use existing send_email function
        send_email([email], subject, body)

    except Exception as e:
        print(f"Error sending guest speaker confirmation email: {e}")

def send_guest_speaker_approval_email(email, full_name, admin_notes):
    """Send approval email for guest speaker application"""
    try:
        subject = "Guest Speaker Application Approved"
        body = f"""
Dear {full_name},

Congratulations! We are pleased to inform you that your guest speaker application has been approved.

{admin_notes if admin_notes else 'We look forward to having you as a guest speaker at our conference.'}

You will receive further details about the conference schedule and logistics soon.

Thanks & regards,
Global Conferences
"""

        send_email([email], subject, body)

    except Exception as e:
        print(f"Error sending guest speaker approval email: {e}")

def send_guest_speaker_rejection_email(email, full_name, admin_notes):
    """Send rejection email for guest speaker application"""
    try:
        subject = "Guest Speaker Application Update"
        body = f"""
Dear {full_name},

Thank you for your interest in becoming a guest speaker at our conference.

After careful review of your application, we regret to inform you that we are unable to accommodate your request at this time.

{admin_notes if admin_notes else 'We encourage you to apply for future conferences and thank you for your interest.'}

Thanks & regards,
Global Conferences
"""

        send_email([email], subject, body)

    except Exception as e:
        print(f"Error sending guest speaker rejection email: {e}")

# Ensure peer-review route is registered (guards against stale dev reloaders or partial imports).
if 'peer_review_process' not in app.view_functions:
    app.add_url_rule(
        '/peer-review-process',
        endpoint='peer_review_process',
        view_func=peer_review_process,
    )

# ─────────────────────────── PUBLICATIONS ───────────────────────────

def _normalize_doi(raw_doi):
    """Normalize a DOI string into (clean_doi, doi_url). Returns (None, None) if invalid."""
    import re
    text = (raw_doi or '').strip()
    if not text:
        return None, None
    # Strip common URL / prefix forms
    text = re.sub(r'^https?://(?:dx\.)?doi\.org/', '', text, flags=re.IGNORECASE)
    text = re.sub(r'^doi:\s*', '', text, flags=re.IGNORECASE)
    text = text.strip()
    # Basic standard DOI syntax: 10.<registrant>/<suffix>
    if not re.match(r'^10\.\d{4,9}/\S+$', text):
        return None, None
    return text, f'https://doi.org/{text}'


def _validate_http_url(raw_url):
    """Ensure an external URL is http:// or https:// without whitespace."""
    url = (raw_url or '').strip()
    if not url:
        return ''
    if any(ch.isspace() for ch in url):
        return None
    lower = url.lower()
    if not (lower.startswith('https://') or lower.startswith('http://')):
        return None
    return url


def _format_authors_display(authors, fallback=''):
    """Return a clean comma-separated display string from structured authors."""
    if isinstance(authors, list):
        names = []
        for a in authors:
            if isinstance(a, dict):
                n = (a.get('name') or '').strip()
                if n:
                    names.append(n)
            elif isinstance(a, str) and a.strip():
                names.append(a.strip())
        if names:
            return ', '.join(names)
    elif isinstance(authors, str) and authors.strip():
        return authors.strip()
    return (fallback or '').strip()


def _parse_published_paper_authors(form):
    """Parse structured authors from form inputs (author_name[] / author_institution[])."""
    names = form.getlist('author_name[]')
    institutions = form.getlist('author_institution[]')
    authors = []
    for idx, raw_name in enumerate(names):
        name = (raw_name or '').strip()
        inst = (institutions[idx] if idx < len(institutions) else '') or ''
        inst = inst.strip()
        if name:
            authors.append({'name': name, 'institution': inst})
    if not authors:
        # Fallback if a plain text field was submitted
        plain = (form.get('authors_text') or '').strip()
        if plain:
            for part in plain.split(','):
                p = part.strip()
                if p:
                    authors.append({'name': p, 'institution': ''})
    return authors, _format_authors_display(authors)


def _sanitize_published_paper(conference_id, paper_id, raw_paper, include_admin_fields=False):
    """Normalize a published paper dict for template consumption. Never leaks admin PDF fields to public views."""
    if not isinstance(raw_paper, dict):
        return None
    paper = dict(raw_paper)
    paper['id'] = paper_id
    paper['conference_id'] = paper.get('conference_id') or conference_id

    # Normalize DOI and external URL
    clean_doi, computed_doi_url = _normalize_doi(paper.get('doi', ''))
    if clean_doi:
        paper['doi'] = clean_doi
        paper['doi_url'] = paper.get('doi_url') or computed_doi_url
    else:
        paper['doi'] = (paper.get('doi') or '').strip()
        paper['doi_url'] = (paper.get('doi_url') or '').strip()

    paper_url = (paper.get('paper_url') or '').strip()
    if not paper_url:
        paper_url = paper['doi_url']
    paper['paper_url'] = paper_url

    # Normalize authors and keywords
    raw_authors = paper.get('authors')
    if isinstance(raw_authors, dict):
        raw_authors = list(raw_authors.values())
    elif not isinstance(raw_authors, list):
        raw_authors = []
    paper['authors'] = raw_authors
    paper['authors_display'] = _format_authors_display(raw_authors, paper.get('authors_display', ''))

    raw_kw = paper.get('keywords')
    if isinstance(raw_kw, str):
        paper['keywords'] = [k.strip() for k in raw_kw.split(',') if k.strip()]
    elif isinstance(raw_kw, list):
        paper['keywords'] = [str(k).strip() for k in raw_kw if str(k).strip()]
    else:
        paper['keywords'] = []

    if not include_admin_fields:
        for admin_key in (
            'admin_pdf_storage_path',
            'admin_pdf_filename',
            'admin_pdf_size',
            'admin_pdf_uploaded_at',
        ):
            paper.pop(admin_key, None)
    else:
        paper['has_admin_pdf'] = bool((paper.get('admin_pdf_storage_path') or '').strip())

    return paper


def _get_published_papers_for_conference(conference_id, include_admin_fields=False):
    """Fetch published papers for a single conference, sorted newest first."""
    if not conference_id:
        return []
    try:
        raw = db.reference(f'published_papers/{conference_id}').get() or {}
        if not isinstance(raw, dict):
            return []
        result = []
        for paper_id, entry in raw.items():
            cleaned = _sanitize_published_paper(conference_id, paper_id, entry, include_admin_fields=include_admin_fields)
            if cleaned:
                result.append(cleaned)
        result.sort(
            key=lambda p: (p.get('published_date') or '', p.get('created_at') or ''),
            reverse=True,
        )
        return result
    except Exception as e:
        print(f'Error fetching published papers for {conference_id}: {e}')
        return []


def _get_all_published_papers(include_admin_fields=False):
    """Return (flat_list, by_conference_dict) of all published papers."""
    try:
        tree = db.reference('published_papers').get() or {}
        if not isinstance(tree, dict):
            return [], {}
        flat = []
        by_conf = {}
        for conference_id, conf_papers in tree.items():
            if not isinstance(conf_papers, dict):
                continue
            conf_list = []
            for paper_id, entry in conf_papers.items():
                cleaned = _sanitize_published_paper(
                    conference_id, paper_id, entry, include_admin_fields=include_admin_fields
                )
                if cleaned:
                    conf_list.append(cleaned)
                    flat.append(cleaned)
            conf_list.sort(
                key=lambda p: (p.get('published_date') or '', p.get('created_at') or ''),
                reverse=True,
            )
            if conf_list:
                by_conf[conference_id] = conf_list
        flat.sort(
            key=lambda p: (str(p.get('year') or ''), p.get('published_date') or '', p.get('created_at') or ''),
            reverse=True,
        )
        return flat, by_conf
    except Exception as e:
        print(f'Error fetching all published papers: {e}')
        return [], {}


def _get_accepted_submissions_for_conference(conference_id):
    """Return accepted (non-deleted) paper submissions for a conference for admin import."""
    if not conference_id:
        return []
    try:
        raw = db.reference(f'conferences/{conference_id}/paper_submissions').get() or {}
        if not isinstance(raw, dict):
            return []
        accepted = []
        for sub_id, sub in raw.items():
            if not isinstance(sub, dict):
                continue
            if sub.get('is_deleted'):
                continue
            if (sub.get('status') or '').strip().lower() != 'accepted':
                continue
            raw_authors = sub.get('authors') or []
            if isinstance(raw_authors, dict):
                raw_authors = list(raw_authors.values())
            norm_authors = []
            for a in raw_authors:
                if isinstance(a, dict):
                    n = (a.get('name') or '').strip()
                    inst = (a.get('institution') or '').strip()
                    if n:
                        norm_authors.append({'name': n, 'institution': inst})
                elif isinstance(a, str) and a.strip():
                    norm_authors.append({'name': a.strip(), 'institution': ''})
            raw_kw = sub.get('keywords') or []
            if isinstance(raw_kw, str):
                kw_list = [k.strip() for k in raw_kw.split(',') if k.strip()]
            elif isinstance(raw_kw, list):
                kw_list = [str(k).strip() for k in raw_kw if str(k).strip()]
            else:
                kw_list = []
            accepted.append({
                'paper_id': sub_id,
                'paper_title': (sub.get('paper_title') or sub.get('title') or '').strip() or 'Untitled',
                'authors': norm_authors,
                'authors_display': _format_authors_display(norm_authors, sub.get('user_email', '')),
                'paper_abstract': (sub.get('paper_abstract') or '').strip(),
                'keywords': kw_list,
                'research_area': (sub.get('research_area') or '').strip(),
                'presentation_type': (sub.get('presentation_type') or '').strip(),
                'submitted_at': sub.get('submitted_at') or '',
                'published_paper_id': (sub.get('published_paper_id') or '').strip(),
                'published_doi': (sub.get('published_doi') or '').strip(),
            })
        accepted.sort(key=lambda s: s.get('submitted_at') or '', reverse=True)
        return accepted
    except Exception as e:
        print(f'Error fetching accepted submissions for {conference_id}: {e}')
        return []


def _sync_submission_publication_meta(conference_id, submission_id, paper_id=None, doi='', doi_url='', paper_url=''):
    """Attach or clear published paper DOI metadata on a linked accepted submission."""
    if not conference_id or not submission_id:
        return
    try:
        sub_ref = db.reference(f'conferences/{conference_id}/paper_submissions/{submission_id}')
        if not sub_ref.get():
            return
        if paper_id and doi:
            sub_ref.update({
                'published_paper_id': paper_id,
                'published_doi': doi,
                'published_doi_url': doi_url,
                'published_paper_url': paper_url or doi_url,
                'published_updated_at': datetime.utcnow().isoformat(),
            })
        else:
            sub_ref.update({
                'published_paper_id': None,
                'published_doi': None,
                'published_doi_url': None,
                'published_paper_url': None,
                'published_updated_at': None,
            })
    except Exception as e:
        print(f'Error syncing submission publication metadata ({conference_id}/{submission_id}): {e}')


def _upload_admin_published_paper_pdf(file_obj, conference_id, paper_id):
    """Upload an optional admin-only PDF for a published paper (NOT made public)."""
    if not file_obj or not getattr(file_obj, 'filename', ''):
        return None, None
    original_name = secure_filename(file_obj.filename)
    if not original_name.lower().endswith('.pdf'):
        return None, 'Only PDF files (.pdf) are allowed for the optional paper archive.'
    data = file_obj.read()
    if not data:
        return None, 'Uploaded PDF file is empty.'
    max_bytes = 25 * 1024 * 1024  # 25 MB
    if len(data) > max_bytes:
        return None, 'PDF file exceeds the 25 MB limit.'
    try:
        bucket = storage.bucket()
        unique_name = f"{uuid.uuid4().hex[:8]}_{original_name}"
        storage_path = f"published_papers_admin/{conference_id}/{paper_id}/{unique_name}"
        blob = bucket.blob(storage_path)
        blob.upload_from_string(data, content_type='application/pdf')
        # Intentionally NOT calling blob.make_public() so only admin routes can access this PDF.
        return {
            'admin_pdf_storage_path': storage_path,
            'admin_pdf_filename': original_name,
            'admin_pdf_size': len(data),
            'admin_pdf_uploaded_at': datetime.utcnow().isoformat(),
        }, None
    except Exception as e:
        print(f'Error uploading admin published paper PDF: {e}')
        return None, f'Failed to upload PDF to storage: {str(e)}'


def _delete_admin_published_paper_pdf(storage_path):
    """Best-effort delete of an admin-only published paper PDF blob."""
    path = (storage_path or '').strip()
    if not path:
        return
    try:
        bucket = storage.bucket()
        blob = bucket.blob(path)
        if blob.exists():
            blob.delete()
    except Exception as e:
        print(f'Error deleting admin published paper PDF ({path}): {e}')


def _get_publications_list():
    """Return publications as a flat list with 'id' injected, sorted newest first."""
    try:
        pubs = db.reference('publications').get() or {}
        result = []
        for pub_id, pub in pubs.items():
            if pub:
                pub['id'] = pub_id
                result.append(pub)
        result.sort(key=lambda p: p.get('created_at', ''), reverse=True)
        return result
    except Exception as e:
        print(f'Error fetching publications: {e}')
        return []


def _extract_start_page_num(pages_str):
    """Extract first numeric page from strings like '1 - 8' or 'pp. 12-24' for Sequence sorting."""
    import re
    m = re.search(r'\d+', str(pages_str or ''))
    return int(m.group(0)) if m else 999999


@app.route('/publications')
def publications():
    """Public-facing publications directory: table of conferences linking to each conference's proceedings."""
    from werkzeug.exceptions import HTTPException
    try:
        # Respect admin visibility toggle (default visible)
        visible = db.reference('publications_settings/visible').get()
        if visible is False:
            from flask import abort
            abort(404)

        pubs = _get_publications_list()
        published_papers, papers_by_conf = _get_all_published_papers(include_admin_fields=False)
        conferences = get_all_conferences() or {}

        # Group external collections by conference_id (plus any unlinked ones)
        collections_by_conf = {}
        unlinked_collections = []
        for pub in pubs:
            cid = (pub.get('conference_id') or '').strip()
            if cid:
                collections_by_conf.setdefault(cid, []).append(pub)
            else:
                unlinked_collections.append(pub)

        # Build unified table rows for all conferences with published papers or proceedings collections
        all_conf_ids = set(papers_by_conf.keys()) | set(collections_by_conf.keys())
        conference_rows = []
        years_set = set()

        for cid in all_conf_ids:
            plist = papers_by_conf.get(cid, [])
            clist = collections_by_conf.get(cid, [])
            conf_obj = conferences.get(cid) or {}
            conf_info = conf_obj.get('basic_info', {}) if isinstance(conf_obj, dict) else {}

            conf_name = (
                conf_info.get('name')
                or (plist[0].get('conference_name') if plist else '')
                or (clist[0].get('conference_name') if clist else '')
                or cid
            )
            conf_year = str(
                conf_info.get('year')
                or (plist[0].get('year') if plist else '')
                or (clist[0].get('year') if clist else '')
                or ''
            ).strip()
            if conf_year:
                years_set.add(conf_year)

            conference_rows.append({
                'conference_id': cid,
                'conference_name': conf_name,
                'conference_code': (conf_obj.get('conference_code') or '') if isinstance(conf_obj, dict) else '',
                'year': conf_year,
                'start_date': conf_info.get('start_date') or '',
                'end_date': conf_info.get('end_date') or '',
                'location': conf_info.get('location') or '',
                'paper_count': len(plist),
                'collections': clist,
                'external_url': (clist[0].get('external_url') if clist else ''),
                'search_blob': ' '.join([
                    conf_name,
                    conf_year,
                    conf_info.get('location') or '',
                    (conf_obj.get('conference_code') or '') if isinstance(conf_obj, dict) else '',
                    ' '.join(p.get('title', '') + ' ' + p.get('doi', '') + ' ' + p.get('authors_display', '') for p in plist),
                ]).lower(),
            })

        conference_rows.sort(key=lambda r: (r['year'], r['conference_name']), reverse=True)
        available_years = sorted(years_set, reverse=True)

        site_design = get_site_design()
        return render_template(
            'user/publications.html',
            conference_rows=conference_rows,
            available_years=available_years,
            total_papers=len(published_papers),
            total_conferences=len(conference_rows),
            unlinked_collections=unlinked_collections,
            site_design=site_design,
        )
    except HTTPException:
        raise
    except Exception as e:
        print(f'Error loading publications page: {e}')
        flash('Unable to load publications at this time.', 'error')
        return render_template(
            'user/publications.html',
            conference_rows=[],
            available_years=[],
            total_papers=0,
            total_conferences=0,
            unlinked_collections=[],
            site_design=get_site_design(),
        )


@app.route('/publications/<conference_id>')
def conference_publications(conference_id):
    """Public-facing proceedings page for a single conference (IEEE Xplore-style paper listing with DOI & Abstract dropdown)."""
    from werkzeug.exceptions import HTTPException
    try:
        visible = db.reference('publications_settings/visible').get()
        if visible is False:
            from flask import abort
            abort(404)

        conference = get_conference_data(conference_id)
        papers = _get_published_papers_for_conference(conference_id, include_admin_fields=False)
        all_collections = _get_publications_list()
        conference_collections = [
            c for c in all_collections if (c.get('conference_id') or '').strip() == conference_id
        ]

        if not conference and not papers and not conference_collections:
            from flask import abort
            abort(404)

        conf_info = (conference or {}).get('basic_info', {}) if isinstance(conference, dict) else {}
        conf_name = (
            conf_info.get('name')
            or (papers[0].get('conference_name') if papers else '')
            or (conference_collections[0].get('conference_name') if conference_collections else '')
            or conference_id
        )
        conf_year = str(
            conf_info.get('year')
            or (papers[0].get('year') if papers else '')
            or (conference_collections[0].get('year') if conference_collections else '')
            or ''
        ).strip()

        # Enrich papers with sequence/page sort index and collect sidebar facets
        author_counts = {}
        affil_counts = {}
        area_counts = {}
        for idx, p in enumerate(papers):
            p['_page_sort'] = _extract_start_page_num(p.get('pages', ''))
            p['_seq'] = idx
            p_authors = p.get('authors') or []
            author_names = []
            affil_names = []
            for a in p_authors:
                if isinstance(a, dict):
                    name = (a.get('name') or '').strip()
                    inst = (a.get('institution') or '').strip()
                else:
                    name = str(a).strip()
                    inst = ''
                if name:
                    author_names.append(name)
                    author_counts[name] = author_counts.get(name, 0) + 1
                if inst:
                    affil_names.append(inst)
                    affil_counts[inst] = affil_counts.get(inst, 0) + 1
            p['_author_names'] = author_names
            p['_affil_names'] = affil_names
            area = (p.get('research_area') or '').strip()
            if area:
                area_counts[area] = area_counts.get(area, 0) + 1

        # Default sort: Sequence (by page number if provided, then created order)
        papers.sort(key=lambda p: (p['_page_sort'], p['_seq']))

        author_facets = sorted(author_counts.items(), key=lambda x: (-x[1], x[0].lower()))
        affiliation_facets = sorted(affil_counts.items(), key=lambda x: (-x[1], x[0].lower()))
        area_facets = sorted(area_counts.items(), key=lambda x: (-x[1], x[0].lower()))

        proceedings_meta = {
            'conference_id': conference_id,
            'name': conf_name,
            'year': conf_year,
            'start_date': conf_info.get('start_date') or '',
            'end_date': conf_info.get('end_date') or '',
            'location': conf_info.get('location') or '',
            'conference_code': (conference or {}).get('conference_code') or '',
            'has_conference_page': bool(conference),
            'collections': conference_collections,
        }

        return render_template(
            'user/conference_publications.html',
            proceedings=proceedings_meta,
            papers=papers,
            author_facets=author_facets,
            affiliation_facets=affiliation_facets,
            area_facets=area_facets,
            site_design=get_site_design(),
        )
    except HTTPException:
        raise
    except Exception as e:
        print(f'Error loading conference publications ({conference_id}): {e}')
        flash('Unable to load conference proceedings at this time.', 'error')
        return redirect(url_for('publications'))


def _require_admin(fn):
    """Simple decorator that blocks non-admin users with a flash + redirect."""
    from functools import wraps
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            flash('Admin access required.', 'danger')
            return redirect(url_for('login'))
        return fn(*args, **kwargs)
    return wrapper


@app.route('/admin/publications', methods=['GET'])
@login_required
@_require_admin
def admin_publications():
    """Admin: list all published papers and external publication collections."""
    pubs = _get_publications_list()
    published_papers, _ = _get_all_published_papers(include_admin_fields=True)
    conferences = get_all_conferences() or {}
    return render_template(
        'admin/publications.html',
        publications=pubs,
        published_papers=published_papers,
        conferences=conferences,
    )


@app.route('/admin/api/conferences/<conference_id>/accepted-submissions', methods=['GET'])
@login_required
@_require_admin
def admin_api_conference_accepted_submissions(conference_id):
    """Admin JSON API: return accepted submissions for a conference to prefill published paper form."""
    accepted = _get_accepted_submissions_for_conference(conference_id)
    return jsonify({'success': True, 'submissions': accepted})


@app.route('/admin/published-papers/create', methods=['GET', 'POST'])
@login_required
@_require_admin
def admin_published_papers_create():
    """Admin: publish a conference paper with DOI (manual entry or imported from accepted submission)."""
    conferences = get_all_conferences() or {}
    preselect_conf = request.args.get('conference_id', '').strip()
    preselect_sub = request.args.get('submission_id', '').strip()
    return_to = request.args.get('return_to', '').strip()

    if request.method == 'POST':
        conference_id = request.form.get('conference_id', '').strip()
        submission_id = request.form.get('submission_id', '').strip()
        title = request.form.get('title', '').strip()
        abstract = request.form.get('abstract', '').strip()
        keywords_raw = request.form.get('keywords', '').strip()
        research_area = request.form.get('research_area', '').strip()
        presentation_type = request.form.get('presentation_type', '').strip()
        year = request.form.get('year', '').strip()
        pages = request.form.get('pages', '').strip()
        volume_issue = request.form.get('volume_issue', '').strip()
        published_date = request.form.get('published_date', '').strip()
        doi_raw = request.form.get('doi', '').strip()
        paper_url_raw = request.form.get('paper_url', '').strip()
        return_to = request.form.get('return_to', '').strip()

        authors, authors_display = _parse_published_paper_authors(request.form)
        keywords = [k.strip() for k in keywords_raw.split(',') if k.strip()]

        draft = {
            'conference_id': conference_id,
            'submission_id': submission_id,
            'title': title,
            'authors': authors,
            'authors_display': authors_display,
            'abstract': abstract,
            'keywords': keywords,
            'research_area': research_area,
            'presentation_type': presentation_type,
            'year': year,
            'pages': pages,
            'volume_issue': volume_issue,
            'published_date': published_date,
            'doi': doi_raw,
            'paper_url': paper_url_raw,
        }

        if not conference_id or conference_id not in conferences:
            flash('Please select a valid conference.', 'danger')
            return render_template('admin/published_paper_form.html', paper=draft, is_edit=False,
                                   conferences=conferences, preselect_conf=conference_id,
                                   preselect_sub=submission_id, return_to=return_to)

        if not title:
            flash('Paper title is required.', 'danger')
            return render_template('admin/published_paper_form.html', paper=draft, is_edit=False,
                                   conferences=conferences, preselect_conf=conference_id,
                                   preselect_sub=submission_id, return_to=return_to)

        if not authors:
            flash('Please enter at least one author.', 'danger')
            return render_template('admin/published_paper_form.html', paper=draft, is_edit=False,
                                   conferences=conferences, preselect_conf=conference_id,
                                   preselect_sub=submission_id, return_to=return_to)

        clean_doi, doi_url = _normalize_doi(doi_raw)
        if not clean_doi:
            flash('Please enter a valid DOI number (e.g., 10.1234/giir.2026.001 or https://doi.org/10.1234/...).', 'danger')
            return render_template('admin/published_paper_form.html', paper=draft, is_edit=False,
                                   conferences=conferences, preselect_conf=conference_id,
                                   preselect_sub=submission_id, return_to=return_to)

        validated_url = _validate_http_url(paper_url_raw)
        if paper_url_raw and validated_url is None:
            flash('Paper URL must start with http:// or https:// and contain no spaces.', 'danger')
            return render_template('admin/published_paper_form.html', paper=draft, is_edit=False,
                                   conferences=conferences, preselect_conf=conference_id,
                                   preselect_sub=submission_id, return_to=return_to)
        final_paper_url = validated_url or doi_url

        conf_data = conferences.get(conference_id, {})
        conf_name = conf_data.get('basic_info', {}).get('name', conference_id)
        if not year:
            year = str(conf_data.get('basic_info', {}).get('year', '') or '')

        now_iso = datetime.utcnow().isoformat()
        paper_record = {
            'conference_id': conference_id,
            'conference_name': conf_name,
            'submission_id': submission_id,
            'title': title,
            'authors': authors,
            'authors_display': authors_display,
            'abstract': abstract,
            'keywords': keywords,
            'research_area': research_area,
            'presentation_type': presentation_type,
            'year': year,
            'pages': pages,
            'volume_issue': volume_issue,
            'published_date': published_date,
            'doi': clean_doi,
            'doi_url': doi_url,
            'paper_url': final_paper_url,
            'created_at': now_iso,
            'updated_at': now_iso,
        }

        try:
            new_ref = db.reference(f'published_papers/{conference_id}').push(paper_record)
            new_paper_id = new_ref.key

            # Optional admin-only PDF upload
            pdf_file = request.files.get('admin_pdf')
            if pdf_file and pdf_file.filename:
                pdf_meta, pdf_err = _upload_admin_published_paper_pdf(pdf_file, conference_id, new_paper_id)
                if pdf_err:
                    new_ref.delete()
                    flash(pdf_err, 'danger')
                    return render_template('admin/published_paper_form.html', paper=draft, is_edit=False,
                                           conferences=conferences, preselect_conf=conference_id,
                                           preselect_sub=submission_id, return_to=return_to)
                if pdf_meta:
                    new_ref.update(pdf_meta)

            if submission_id:
                _sync_submission_publication_meta(
                    conference_id, submission_id, new_paper_id, clean_doi, doi_url, final_paper_url
                )

            flash('Published paper added successfully.', 'success')
            if return_to == 'conference':
                return redirect(url_for('admin_conference_details', conference_id=conference_id) + '#published-papers')
            if return_to == 'submissions':
                return redirect(url_for('admin_submissions'))
            return redirect(url_for('admin_publications'))
        except Exception as e:
            print(f'Error creating published paper: {e}')
            flash(f'Error saving published paper: {str(e)}', 'danger')
            return render_template('admin/published_paper_form.html', paper=draft, is_edit=False,
                                   conferences=conferences, preselect_conf=conference_id,
                                   preselect_sub=submission_id, return_to=return_to)

    # GET: optional prefill from accepted submission
    prefill = None
    if preselect_conf and preselect_sub:
        accepted = _get_accepted_submissions_for_conference(preselect_conf)
        match = next((s for s in accepted if s['paper_id'] == preselect_sub), None)
        if match:
            conf_year = str((conferences.get(preselect_conf) or {}).get('basic_info', {}).get('year', '') or '')
            prefill = {
                'conference_id': preselect_conf,
                'submission_id': preselect_sub,
                'title': match['paper_title'],
                'authors': match['authors'],
                'authors_display': match['authors_display'],
                'abstract': match['paper_abstract'],
                'keywords': match['keywords'],
                'research_area': match['research_area'],
                'presentation_type': match['presentation_type'],
                'year': conf_year,
                'doi': match.get('published_doi', ''),
            }

    return render_template(
        'admin/published_paper_form.html',
        paper=prefill,
        is_edit=False,
        conferences=conferences,
        preselect_conf=preselect_conf,
        preselect_sub=preselect_sub,
        return_to=return_to,
    )


@app.route('/admin/published-papers/<conference_id>/<paper_id>/edit', methods=['GET', 'POST'])
@login_required
@_require_admin
def admin_published_papers_edit(conference_id, paper_id):
    """Admin: edit an existing published paper and its DOI / optional admin PDF."""
    conferences = get_all_conferences() or {}
    return_to = request.args.get('return_to', '').strip()

    paper_ref = db.reference(f'published_papers/{conference_id}/{paper_id}')
    existing = paper_ref.get()
    if not existing:
        flash('Published paper not found.', 'danger')
        return redirect(url_for('admin_publications'))

    paper_data = _sanitize_published_paper(conference_id, paper_id, existing, include_admin_fields=True)

    if request.method == 'POST':
        new_conf_id = request.form.get('conference_id', '').strip()
        submission_id = request.form.get('submission_id', '').strip()
        title = request.form.get('title', '').strip()
        abstract = request.form.get('abstract', '').strip()
        keywords_raw = request.form.get('keywords', '').strip()
        research_area = request.form.get('research_area', '').strip()
        presentation_type = request.form.get('presentation_type', '').strip()
        year = request.form.get('year', '').strip()
        pages = request.form.get('pages', '').strip()
        volume_issue = request.form.get('volume_issue', '').strip()
        published_date = request.form.get('published_date', '').strip()
        doi_raw = request.form.get('doi', '').strip()
        paper_url_raw = request.form.get('paper_url', '').strip()
        remove_pdf = request.form.get('remove_admin_pdf') == '1'
        return_to = request.form.get('return_to', '').strip()

        authors, authors_display = _parse_published_paper_authors(request.form)
        keywords = [k.strip() for k in keywords_raw.split(',') if k.strip()]

        draft = dict(paper_data)
        draft.update({
            'conference_id': new_conf_id,
            'submission_id': submission_id,
            'title': title,
            'authors': authors,
            'authors_display': authors_display,
            'abstract': abstract,
            'keywords': keywords,
            'research_area': research_area,
            'presentation_type': presentation_type,
            'year': year,
            'pages': pages,
            'volume_issue': volume_issue,
            'published_date': published_date,
            'doi': doi_raw,
            'paper_url': paper_url_raw,
        })

        if not new_conf_id or new_conf_id not in conferences:
            flash('Please select a valid conference.', 'danger')
            return render_template('admin/published_paper_form.html', paper=draft, is_edit=True,
                                   conferences=conferences, preselect_conf=new_conf_id,
                                   preselect_sub=submission_id, return_to=return_to)
        if not title:
            flash('Paper title is required.', 'danger')
            return render_template('admin/published_paper_form.html', paper=draft, is_edit=True,
                                   conferences=conferences, preselect_conf=new_conf_id,
                                   preselect_sub=submission_id, return_to=return_to)
        if not authors:
            flash('Please enter at least one author.', 'danger')
            return render_template('admin/published_paper_form.html', paper=draft, is_edit=True,
                                   conferences=conferences, preselect_conf=new_conf_id,
                                   preselect_sub=submission_id, return_to=return_to)

        clean_doi, doi_url = _normalize_doi(doi_raw)
        if not clean_doi:
            flash('Please enter a valid DOI number (e.g., 10.1234/giir.2026.001).', 'danger')
            return render_template('admin/published_paper_form.html', paper=draft, is_edit=True,
                                   conferences=conferences, preselect_conf=new_conf_id,
                                   preselect_sub=submission_id, return_to=return_to)

        validated_url = _validate_http_url(paper_url_raw)
        if paper_url_raw and validated_url is None:
            flash('Paper URL must start with http:// or https:// and contain no spaces.', 'danger')
            return render_template('admin/published_paper_form.html', paper=draft, is_edit=True,
                                   conferences=conferences, preselect_conf=new_conf_id,
                                   preselect_sub=submission_id, return_to=return_to)
        final_paper_url = validated_url or doi_url

        conf_data = conferences.get(new_conf_id, {})
        conf_name = conf_data.get('basic_info', {}).get('name', new_conf_id)
        if not year:
            year = str(conf_data.get('basic_info', {}).get('year', '') or '')

        updated = {
            'conference_id': new_conf_id,
            'conference_name': conf_name,
            'submission_id': submission_id,
            'title': title,
            'authors': authors,
            'authors_display': authors_display,
            'abstract': abstract,
            'keywords': keywords,
            'research_area': research_area,
            'presentation_type': presentation_type,
            'year': year,
            'pages': pages,
            'volume_issue': volume_issue,
            'published_date': published_date,
            'doi': clean_doi,
            'doi_url': doi_url,
            'paper_url': final_paper_url,
            'created_at': existing.get('created_at') or datetime.utcnow().isoformat(),
            'updated_at': datetime.utcnow().isoformat(),
            'admin_pdf_storage_path': existing.get('admin_pdf_storage_path') or '',
            'admin_pdf_filename': existing.get('admin_pdf_filename') or '',
            'admin_pdf_size': existing.get('admin_pdf_size') or 0,
            'admin_pdf_uploaded_at': existing.get('admin_pdf_uploaded_at') or '',
        }

        old_pdf_path = existing.get('admin_pdf_storage_path') or ''
        pdf_file = request.files.get('admin_pdf')

        if pdf_file and pdf_file.filename:
            pdf_meta, pdf_err = _upload_admin_published_paper_pdf(pdf_file, new_conf_id, paper_id)
            if pdf_err:
                flash(pdf_err, 'danger')
                return render_template('admin/published_paper_form.html', paper=draft, is_edit=True,
                                       conferences=conferences, preselect_conf=new_conf_id,
                                       preselect_sub=submission_id, return_to=return_to)
            updated.update(pdf_meta)
            if old_pdf_path and old_pdf_path != pdf_meta.get('admin_pdf_storage_path'):
                _delete_admin_published_paper_pdf(old_pdf_path)
        elif remove_pdf and old_pdf_path:
            _delete_admin_published_paper_pdf(old_pdf_path)
            updated['admin_pdf_storage_path'] = ''
            updated['admin_pdf_filename'] = ''
            updated['admin_pdf_size'] = 0
            updated['admin_pdf_uploaded_at'] = ''

        try:
            old_sub_id = (existing.get('submission_id') or '').strip()
            if new_conf_id != conference_id:
                db.reference(f'published_papers/{new_conf_id}/{paper_id}').set(updated)
                paper_ref.delete()
                if old_sub_id:
                    _sync_submission_publication_meta(conference_id, old_sub_id, None)
            else:
                paper_ref.update(updated)
                if old_sub_id and old_sub_id != submission_id:
                    _sync_submission_publication_meta(conference_id, old_sub_id, None)

            if submission_id:
                _sync_submission_publication_meta(
                    new_conf_id, submission_id, paper_id, clean_doi, doi_url, final_paper_url
                )

            flash('Published paper updated successfully.', 'success')
            if return_to == 'conference':
                return redirect(url_for('admin_conference_details', conference_id=new_conf_id) + '#published-papers')
            if return_to == 'submissions':
                return redirect(url_for('admin_submissions'))
            return redirect(url_for('admin_publications'))
        except Exception as e:
            print(f'Error updating published paper: {e}')
            flash(f'Error updating published paper: {str(e)}', 'danger')

    return render_template(
        'admin/published_paper_form.html',
        paper=paper_data,
        is_edit=True,
        conferences=conferences,
        preselect_conf=conference_id,
        preselect_sub=paper_data.get('submission_id', ''),
        return_to=return_to,
    )


@app.route('/admin/published-papers/<conference_id>/<paper_id>/delete', methods=['POST'])
@login_required
@_require_admin
def admin_published_papers_delete(conference_id, paper_id):
    """Admin: delete a published paper and its optional admin-only PDF."""
    return_to = request.form.get('return_to', '').strip()
    try:
        paper_ref = db.reference(f'published_papers/{conference_id}/{paper_id}')
        existing = paper_ref.get() or {}
        if existing.get('admin_pdf_storage_path'):
            _delete_admin_published_paper_pdf(existing.get('admin_pdf_storage_path'))
        if existing.get('submission_id'):
            _sync_submission_publication_meta(conference_id, existing.get('submission_id'), None)
        paper_ref.delete()
        flash('Published paper deleted.', 'success')
    except Exception as e:
        print(f'Error deleting published paper: {e}')
        flash(f'Error deleting published paper: {str(e)}', 'danger')

    if return_to == 'conference':
        return redirect(url_for('admin_conference_details', conference_id=conference_id) + '#published-papers')
    return redirect(url_for('admin_publications'))


@app.route('/admin/published-papers/<conference_id>/<paper_id>/pdf', methods=['GET'])
@login_required
@_require_admin
def admin_published_paper_pdf(conference_id, paper_id):
    """Admin-only route to view/download the optional archived PDF of a published paper."""
    try:
        existing = db.reference(f'published_papers/{conference_id}/{paper_id}').get() or {}
        storage_path = (existing.get('admin_pdf_storage_path') or '').strip()
        if not storage_path:
            flash('No archived PDF is attached to this published paper.', 'warning')
            return redirect(url_for('admin_publications'))
        bucket = storage.bucket()
        blob = bucket.blob(storage_path)
        if not blob.exists():
            flash('Archived PDF could not be found in storage.', 'danger')
            return redirect(url_for('admin_publications'))
        pdf_bytes = blob.download_as_bytes()
        filename = existing.get('admin_pdf_filename') or f'{paper_id}.pdf'
        return send_file(
            BytesIO(pdf_bytes),
            mimetype='application/pdf',
            as_attachment=False,
            download_name=filename,
        )
    except Exception as e:
        print(f'Error serving admin published paper PDF: {e}')
        flash(f'Error loading PDF: {str(e)}', 'danger')
        return redirect(url_for('admin_publications'))


@app.route('/admin/publications/create', methods=['GET', 'POST'])
@login_required
@_require_admin
def admin_publications_create():
    """Admin: create a new publication."""
    conferences = get_all_conferences() or {}

    if request.method == 'POST':
        conference_id  = request.form.get('conference_id', '').strip()
        title          = request.form.get('title', '').strip()
        description    = request.form.get('description', '').strip()
        external_url   = request.form.get('external_url', '').strip()
        year           = request.form.get('year', '').strip()

        # Validation
        if not conference_id:
            flash('Please select a conference.', 'danger')
            return render_template('admin/publications_form.html', pub=None, conferences=conferences)
        if not external_url:
            flash('External URL is required.', 'danger')
            return render_template('admin/publications_form.html', pub=None, conferences=conferences)

        # Resolve conference name
        conf_data = conferences.get(conference_id, {})
        conf_name = conf_data.get('basic_info', {}).get('name', conference_id)

        # Auto-fill year from conference if not provided
        if not year:
            year = str(conf_data.get('basic_info', {}).get('year', ''))

        now_iso = datetime.utcnow().isoformat()
        pub_data = {
            'conference_id':   conference_id,
            'conference_name': conf_name,
            'title':           title,
            'description':     description,
            'external_url':    external_url,
            'year':            year,
            'created_at':      now_iso,
            'updated_at':      now_iso,
        }

        try:
            db.reference('publications').push(pub_data)
            flash('Publication created successfully.', 'success')
            return redirect(url_for('admin_publications'))
        except Exception as e:
            print(f'Error creating publication: {e}')
            flash(f'Error saving publication: {str(e)}', 'danger')

    return render_template('admin/publications_form.html', pub=None, conferences=conferences)


@app.route('/admin/publications/<pub_id>/edit', methods=['GET', 'POST'])
@login_required
@_require_admin
def admin_publications_edit(pub_id):
    """Admin: edit an existing publication."""
    conferences = get_all_conferences() or {}

    try:
        pub_ref  = db.reference(f'publications/{pub_id}')
        pub_data = pub_ref.get()
    except Exception as e:
        flash(f'Publication not found: {e}', 'danger')
        return redirect(url_for('admin_publications'))

    if not pub_data:
        flash('Publication not found.', 'danger')
        return redirect(url_for('admin_publications'))

    pub_data['id'] = pub_id  # inject id for template

    if request.method == 'POST':
        conference_id  = request.form.get('conference_id', '').strip()
        title          = request.form.get('title', '').strip()
        description    = request.form.get('description', '').strip()
        external_url   = request.form.get('external_url', '').strip()
        year           = request.form.get('year', '').strip()

        if not conference_id:
            flash('Please select a conference.', 'danger')
            return render_template('admin/publications_form.html', pub=pub_data, conferences=conferences)
        if not external_url:
            flash('External URL is required.', 'danger')
            return render_template('admin/publications_form.html', pub=pub_data, conferences=conferences)

        conf_data = conferences.get(conference_id, {})
        conf_name = conf_data.get('basic_info', {}).get('name', conference_id)

        if not year:
            year = str(conf_data.get('basic_info', {}).get('year', ''))

        updates = {
            'conference_id':   conference_id,
            'conference_name': conf_name,
            'title':           title,
            'description':     description,
            'external_url':    external_url,
            'year':            year,
            'updated_at':      datetime.utcnow().isoformat(),
        }

        try:
            pub_ref.update(updates)
            flash('Publication updated successfully.', 'success')
            return redirect(url_for('admin_publications'))
        except Exception as e:
            print(f'Error updating publication: {e}')
            flash(f'Error updating publication: {str(e)}', 'danger')

    return render_template('admin/publications_form.html', pub=pub_data, conferences=conferences)


@app.route('/admin/publications/<pub_id>/delete', methods=['POST'])
@login_required
@_require_admin
def admin_publications_delete(pub_id):
    """Admin: delete a publication."""
    try:
        db.reference(f'publications/{pub_id}').delete()
        flash('Publication deleted.', 'success')
    except Exception as e:
        print(f'Error deleting publication: {e}')
        flash(f'Error deleting publication: {str(e)}', 'danger')
    return redirect(url_for('admin_publications'))


@app.route('/admin/publications/settings', methods=['POST'])
@login_required
@_require_admin
def admin_publications_settings():
    """Admin: toggle the public visibility of the publications page."""
    try:
        # Accept JSON (fetch) or form POST
        if request.is_json:
            data = request.get_json(force=True) or {}
            visible = bool(data.get('visible', True))
        else:
            visible = request.form.get('visible', 'true').lower() == 'true'

        db.reference('publications_settings').set({'visible': visible})

        if request.is_json:
            return jsonify({'success': True, 'visible': visible})

        flash(
            'Publications page is now ' + ('visible to users.' if visible else 'hidden from users.'),
            'success'
        )
    except Exception as e:
        print(f'Error updating publications settings: {e}')
        if request.is_json:
            return jsonify({'success': False, 'error': str(e)}), 500
        flash(f'Error updating settings: {str(e)}', 'danger')

    return redirect(url_for('admin_publications'))

# ─────────────────────── END PUBLICATIONS ───────────────────────────

if __name__ == '__main__':
    # Create admin user on startup
    with app.app_context():
        create_admin_user()
    
    port = int(os.environ.get('PORT', 5001))
    app.run(debug=True, host='0.0.0.0', port=port)

