# app.py
import streamlit as st
import pytesseract
from PIL import Image
import cv2
import numpy as np
import pandas as pd
from datetime import datetime, timedelta
import re
import sqlite3
import hashlib
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import os
import sys

# ===========================
# CONFIGURATION
# ===========================
# Tesseract path (default Windows)
pytesseract.pytesseract.tesseract_cmd = r'C:\Program Files\Tesseract-OCR\tesseract.exe'

# Email Configuration (replace with env var in prod)
SMTP_SERVER = "smtp.gmail.com"
SMTP_PORT = 587
SENDER_EMAIL = "vasanthchitra12@gmail.com"
SENDER_PASSWORD = "ydsr fiui dabk oyan"  # Replace with secure secret in production

DB_PATH = os.path.join(os.path.dirname(__file__), "vaultsync.db")

# ===========================
# DATABASE MODULE (auto-add last_emailed)
# ===========================
def init_database():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    c = conn.cursor()

    c.execute('''CREATE TABLE IF NOT EXISTS users
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  username TEXT UNIQUE NOT NULL,
                  password_hash TEXT NOT NULL,
                  role TEXT DEFAULT 'user',
                  mobile_number TEXT,
                  email TEXT,
                  notifications_enabled INTEGER DEFAULT 1,
                  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')

    c.execute('''CREATE TABLE IF NOT EXISTS food_items
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  user_id INTEGER,
                  product_name TEXT,
                  expiry_date DATE,
                  quantity TEXT,
                  category TEXT,
                  date_added TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                  notified INTEGER DEFAULT 0,
                  FOREIGN KEY (user_id) REFERENCES users (id))''')

    # ensure last_emailed column exists (safe)
    try:
        c.execute("ALTER TABLE food_items ADD COLUMN last_emailed DATE;")
    except Exception:
        # column probably already exists - ignore
        pass

    # Create founder account (hidden credentials)
    c.execute("SELECT * FROM users WHERE username='founder'")
    if not c.fetchone():
        founder_hash = hashlib.sha256('founder@2025'.encode()).hexdigest()
        c.execute("INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
                  ('founder', founder_hash, 'admin'))

    conn.commit()
    return conn

# ===========================
# ENHANCED OCR MODULE
# ===========================
def advanced_image_preprocessing(image):
    img_array = np.array(image.convert('RGB'))
    processed_versions = []
    gray = cv2.cvtColor(img_array, cv2.COLOR_RGB2GRAY)

    # scale
    scale_percent = 200
    width = int(gray.shape[1] * scale_percent / 100)
    height = int(gray.shape[0] * scale_percent / 100)
    try:
        scaled = cv2.resize(gray, (width, height), interpolation=cv2.INTER_CUBIC)
        processed_versions.append(('Scaled', scaled))
    except Exception:
        processed_versions.append(('Scaled', gray))

    # CLAHE
    try:
        clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
        enhanced = clahe.apply(gray)
        processed_versions.append(('Enhanced', enhanced))
    except Exception:
        processed_versions.append(('Enhanced', gray))

    # Otsu
    try:
        _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        processed_versions.append(('Otsu', otsu))
    except Exception:
        processed_versions.append(('Otsu', gray))

    # Adaptive
    try:
        adaptive = cv2.adaptiveThreshold(enhanced, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                         cv2.THRESH_BINARY, 15, 5)
        processed_versions.append(('Adaptive', adaptive))
    except Exception:
        pass

    # Denoised
    try:
        denoised = cv2.fastNlMeansDenoising(gray, None, 10, 7, 21)
        _, denoised_binary = cv2.threshold(denoised, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        processed_versions.append(('Denoised', denoised_binary))
    except Exception:
        pass

    return processed_versions

def extract_text_from_image(image):
    all_text_results = []
    processed_images = advanced_image_preprocessing(image)

    psm_configs = [
        (6, '--psm 6 --oem 3'), (7, '--psm 7 --oem 3'),
        (11, '--psm 11 --oem 3'), (3, '--psm 3 --oem 3')
    ]

    for method_name, processed_img in processed_images:
        pil_img = Image.fromarray(processed_img)
        for psm_num, config in psm_configs:
            try:
                text = pytesseract.image_to_string(pil_img, config=config, lang='eng')
                if text and text.strip() and len(text.strip()) > 5:
                    all_text_results.append({
                        'method': method_name, 'psm': psm_num, 'text': text,
                        'confidence': len([c for c in text if c.isalnum()])
                    })
            except Exception:
                continue

    all_text_results.sort(key=lambda x: x['confidence'], reverse=True)
    combined_text = "\n".join([result['text'] for result in all_text_results[:5]])
    return combined_text, all_text_results

def clean_ocr_text(text):
    cleaned = re.sub(r'[^\w\s\-/\.:,]', '', text or '')
    cleaned = re.sub(r'\s+', ' ', cleaned)
    return cleaned.strip()

def extract_product_info(text):
    cleaned_text = clean_ocr_text(text)
    lines = [line.strip() for line in cleaned_text.split('\n') if line.strip()]

    valid_lines = []
    for line in lines:
        if len(line) < 3:
            continue
        if len(line) > 0 and sum(c.isdigit() for c in line) / max(len(line), 1) > 0.7:
            continue
        if sum(not c.isalnum() and c != ' ' for c in line) / max(len(line), 1) > 0.5:
            continue
        if sum(c.isalpha() for c in line) >= 3:
            valid_lines.append(line)

    product_name = valid_lines[0] if valid_lines else "Food Product"
    product_name = re.sub(r'[^a-zA-Z0-9\s&-]', '', product_name)
    product_name = ' '.join(product_name.split())[:100]

    return {'product_name': product_name if product_name.strip() else "Food Product", 'full_text': text}

def parse_date_string(date_str):
    if not date_str:
        return None
    date_formats = ['%d/%m/%Y', '%d-%m-%Y', '%d.%m.%Y', '%d/%m/%y', '%m/%d/%Y',
                    '%Y/%m/%d', '%d %B %Y', '%d %b %Y', '%m/%Y', '%d%m%Y', '%d%m%y']
    date_str = date_str.strip()
    if date_str.isdigit():
        try:
            if len(date_str) == 8:
                return datetime.strptime(date_str, '%d%m%Y').date()
            elif len(date_str) == 6:
                return datetime.strptime(date_str, '%d%m%y').date()
        except Exception:
            pass

    for fmt in date_formats:
        try:
            parsed = datetime.strptime(date_str, fmt).date()
            return parsed
        except Exception:
            continue
    return None

def extract_expiry_date(text):
    cleaned_text = clean_ocr_text(text)
    if not cleaned_text:
        return None
    text_upper = cleaned_text.upper()
    text_upper = text_upper.replace('O', '0').replace('I', '1').replace('L', '1')
    text_upper = text_upper.replace('S', '5').replace('Z', '2').replace('B', '8')

    patterns = [
        r'(?:EXP|EXPIRY|BEST BEFORE|USE BY|BB|MFG|EXPIRES)[:\s]*(\d{1,2}[/\-\.]\d{1,2}[/\-\.]\d{2,4})',
        r'(?:EXP|EXPIRY|BEST BEFORE|USE BY|BB)[:\s]*(\d{1,2}[/\-\.]\d{4})',
        r'(?:EXP|EXPIRY|BEST BEFORE)[:\s]*([A-Z]{3,9}\s+\d{1,2},?\s+\d{2,4})',
        r'(?:^|\s)(\d{1,2}[/\-\.]\d{1,2}[/\-\.]\d{2,4})(?:\s|$)',
        r'(?:EXP|EXPIRY|BB)[:\s]*(\d{6,8})(?:\s|$)',
    ]

    found_dates = []
    for pattern in patterns:
        for match in re.finditer(pattern, text_upper, re.IGNORECASE):
            date_str = match.group(1).strip()
            parsed_date = parse_date_string(date_str)
            if parsed_date:
                today = datetime.now().date()
                days_diff = (parsed_date - today).days
                if -365 <= days_diff <= 3650:
                    found_dates.append(parsed_date)

    if found_dates:
        candidates = [d for d in found_dates if d >= datetime.now().date() - timedelta(days=30)]
        return min(candidates) if candidates else min(found_dates)
    return None

# ===========================
# NOTIFICATION MODULE
# ===========================
def send_email_notification(recipient_email, subject, body):
    try:
        message = MIMEMultipart()
        message['From'] = SENDER_EMAIL
        message['To'] = recipient_email
        message['Subject'] = subject
        message.attach(MIMEText(body, 'html'))

        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
            server.starttls()
            server.login(SENDER_EMAIL, SENDER_PASSWORD)
            server.send_message(message)
        return True, "Email sent!"
    except Exception as e:
        return False, f"Error: {str(e)}"

def send_sms_notification(mobile_number, message):
    try:
        return True, f"SMS simulated to {mobile_number}: {message}"
    except Exception as e:
        return False, f"Error: {str(e)}"

def create_email_html(alerts, username):
    # keep same HTML you provided
    html = f"""
    <html>
    <head>
        <style>
            .container {{ max-width: 600px; margin: 0 auto; background: white; padding: 20px; font-family: Arial, sans-serif; }}
            .header {{ background: linear-gradient(135deg, #4CAF50, #45a049); color: white; padding: 20px; text-align: center; }}
            .alert-critical {{ background: #ffebee; border-left: 4px solid #f44336; padding: 10px; margin: 10px 0; }}
            .alert-high {{ background: #fff3e0; border-left: 4px solid #ff9800; padding: 10px; margin: 10px 0; }}
            .item-row {{ padding: 10px 0; border-bottom: 1px solid #f0f0f0; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header"><h1>🔔 Food Expiry Alert</h1></div>
            <p>Hello {username},</p>
            <p>Items expiring soon:</p>
    """
    for alert in alerts:
        if alert.get('urgency') == 'critical':
            html += f'<div class="alert-critical"><strong>EXPIRED:</strong> {alert["item"]}</div>'
        elif alert.get('urgency') == 'high':
            html += f'<div class="alert-high"><strong>URGENT:</strong> {alert["item"]} (expires in {alert["days"]} days)</div>'
        else:
            html += f'<div class="item-row">{alert["item"]} — expires in {alert["days"]} days</div>'

    html += """
            <p>Please use these items soon!</p>
            <p>— Smart Food Waste Management</p>
        </div>
    </body>
    </html>
    """
    return html

# ===========================
# AUTHENTICATION MODULE
# ===========================
def hash_password(password):
    return hashlib.sha256(password.encode()).hexdigest()

def create_user(conn, username, password, mobile=None, email=None, role='user'):
    try:
        c = conn.cursor()
        c.execute("INSERT INTO users (username, password_hash, role, mobile_number, email) VALUES (?, ?, ?, ?, ?)",
                  (username, hash_password(password), role, mobile, email))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False

def authenticate_user(conn, username, password):
    c = conn.cursor()
    c.execute("SELECT id, role, mobile_number, email, password_hash FROM users WHERE username=?", (username,))
    row = c.fetchone()
    if not row:
        return None
    user_id, role, mobile, email, stored_hash = row
    if hash_password(password) == stored_hash:
        return {'id': user_id, 'role': role, 'mobile': mobile, 'email': email}
    return None

def update_user_contact(conn, user_id, mobile, email):
    c = conn.cursor()
    c.execute("UPDATE users SET mobile_number=?, email=? WHERE id=?", (mobile, email, user_id))
    conn.commit()

def get_user_contact(conn, user_id):
    c = conn.cursor()
    c.execute("SELECT mobile_number, email FROM users WHERE id=?", (user_id,))
    result = c.fetchone()
    return result if result else (None, None)

def get_all_users(conn):
    return pd.read_sql_query("SELECT id, username, role, created_at FROM users ORDER BY created_at DESC", conn)

def delete_user(conn, user_id):
    c = conn.cursor()
    c.execute("DELETE FROM food_items WHERE user_id = ?", (user_id,))
    c.execute("DELETE FROM users WHERE id = ?", (user_id,))
    conn.commit()

# ===========================
# VAULTSYNC MODULE
# ===========================
def add_food_item(conn, user_id, product_name, expiry_date, quantity, category):
    c = conn.cursor()
    if isinstance(expiry_date, datetime):
        expiry_str = expiry_date.strftime('%Y-%m-%d')
    else:
        expiry_str = str(expiry_date)
    c.execute('''INSERT INTO food_items (user_id, product_name, expiry_date, quantity, category, last_emailed)
                 VALUES (?, ?, ?, ?, ?, NULL)''', (user_id, product_name, expiry_str, quantity, category))
    conn.commit()

def get_user_inventory(conn, user_id):
    query = '''SELECT id, product_name, expiry_date, quantity, category, date_added, last_emailed
               FROM food_items WHERE user_id = ? ORDER BY expiry_date ASC'''
    return pd.read_sql_query(query, conn, params=(user_id,))

def delete_food_item(conn, item_id):
    c = conn.cursor()
    c.execute("DELETE FROM food_items WHERE id = ?", (item_id,))
    conn.commit()

def update_food_expiry(conn, item_id, new_date):
    c = conn.cursor()
    if isinstance(new_date, datetime):
        new_date_str = new_date.strftime('%Y-%m-%d')
    elif isinstance(new_date, str):
        new_date_str = new_date
    else:
        new_date_str = new_date.strftime('%Y-%m-%d')
    c.execute("UPDATE food_items SET expiry_date=?, last_emailed=NULL WHERE id=?", (new_date_str, item_id))
    conn.commit()

def get_all_inventory(conn):
    query = '''SELECT f.id, u.username, f.product_name, f.expiry_date, f.quantity, f.category, f.last_emailed
               FROM food_items f JOIN users u ON f.user_id = u.id ORDER BY f.expiry_date ASC'''
    return pd.read_sql_query(query, conn)

# ===========================
# RECIPES & MATCHING (kept your recipes + extras)
# ===========================
def check_expiry_alerts(inventory_df):
    today = datetime.now().date()
    alerts = []
    if inventory_df is None or inventory_df.empty:
        return alerts
    for _, item in inventory_df.iterrows():
        try:
            expiry_raw = item.get('expiry_date')
            if pd.isna(expiry_raw):
                continue
            if isinstance(expiry_raw, str):
                try:
                    expiry_date = datetime.strptime(expiry_raw, '%Y-%m-%d').date()
                except Exception:
                    expiry_date = parse_date_string(expiry_raw)
            elif isinstance(expiry_raw, (datetime, pd.Timestamp)):
                expiry_date = expiry_raw.date()
            else:
                expiry_date = parse_date_string(str(expiry_raw))
            if not expiry_date:
                continue
            days_until_expiry = (expiry_date - today).days
            if days_until_expiry <= 0:
                alerts.append({'id': int(item['id']), 'item': item['product_name'], 'status': 'EXPIRED', 'days': days_until_expiry, 'urgency': 'critical'})
            elif days_until_expiry <= 3:
                alerts.append({'id': int(item['id']), 'item': item['product_name'], 'status': 'URGENT', 'days': days_until_expiry, 'urgency': 'high'})
            elif days_until_expiry <= 7:
                alerts.append({'id': int(item['id']), 'item': item['product_name'], 'status': 'SOON', 'days': days_until_expiry, 'urgency': 'medium'})
        except Exception:
            continue
    return alerts

def get_comprehensive_recipe_database():
    # kept representative sample (your recipes)
    return [
        {
           'recipe_name': 'Milk Tea',
           'ingredients': ['milk', 'tea', 'sugar', 'water'],
           'instructions': 'Boil water, add tea, strain, add milk and sugar.',
           'category': 'Beverage', 'prep_time': '10 mins',
           'servings': '2', 'cuisine': 'Indian'
       },

       {
           'recipe_name': 'Masala Milk',
           'ingredients': ['milk', 'sugar', 'cardamom', 'saffron'],
           'instructions': 'Boil milk with saffron and cardamom. Add sugar and serve warm.',
           'category': 'Beverage', 'prep_time': '15 mins',
           'servings': '2', 'cuisine': 'Indian'
       },

       {
           'recipe_name': 'Milk Porridge',
           'ingredients': ['milk', 'rice', 'sugar', 'salt'],
           'instructions': 'Cook rice in milk, add sugar and a pinch of salt.',
           'category': 'Breakfast', 'prep_time': '20 mins',
           'servings': '2', 'cuisine': 'Indian'
       },

       {
           'recipe_name': 'Custard',
           'ingredients': ['milk', 'custard powder', 'sugar', 'fruits'],
           'instructions': 'Boil milk, add custard slurry, cook until thick.',
           'category': 'Dessert', 'prep_time': '15 mins',
           'servings': '4', 'cuisine': 'Continental'
       },

       {
           'recipe_name': 'Pancakes',
           'ingredients': ['milk', 'eggs', 'flour', 'sugar', 'oil', 'salt'],
           'instructions': 'Mix batter, pour on pan, cook both sides.',
           'category': 'Breakfast', 'prep_time': '15 mins',
           'servings': '3', 'cuisine': 'American'
       },

       # ===================
       # OIL BASED RECIPES
       # ===================

       {
           'recipe_name': 'Poori',
           'ingredients': ['flour', 'salt', 'oil', 'water'],
           'instructions': 'Make dough, roll small discs, deep fry.',
           'category': 'Main Course', 'prep_time': '20 mins',
           'servings': '3', 'cuisine': 'Indian'
       },

       {
           'recipe_name': 'Aloo Fry',
           'ingredients': ['potato', 'oil', 'salt', 'turmeric', 'chili powder'],
           'instructions': 'Fry potatoes with spices until crispy.',
           'category': 'Side Dish', 'prep_time': '15 mins',
           'servings': '3', 'cuisine': 'Indian'
       },

       {
           'recipe_name': 'Fried Rice',
           'ingredients': ['rice', 'oil', 'salt', 'carrot', 'peas', 'onion'],
           'instructions': 'Stir fry veggies, add rice, season and toss.',
           'category': 'Main Course', 'prep_time': '20 mins',
           'servings': '2', 'cuisine': 'Chinese'
       },

       {
           'recipe_name': 'Omelette',
           'ingredients': ['eggs', 'oil', 'onion', 'salt', 'pepper'],
           'instructions': 'Beat eggs, pour on pan, add onions and spices.',
           'category': 'Breakfast', 'prep_time': '10 mins',
           'servings': '1', 'cuisine': 'Continental'
       },

       # ===================
       # SALT-BASED QUICK SNACKS
       # ===================

       {
           'recipe_name': 'Salted Popcorn',
           'ingredients': ['corn', 'oil', 'salt'],
           'instructions': 'Heat oil, add corn, pop and sprinkle salt.',
           'category': 'Snack', 'prep_time': '10 mins',
           'servings': '2', 'cuisine': 'American'
       },

       {
           'recipe_name': 'French Fries',
           'ingredients': ['potato', 'oil', 'salt'],
           'instructions': 'Cut potatoes, deep fry, season with salt.',
           'category': 'Snack', 'prep_time': '15 mins',
           'servings': '2', 'cuisine': 'Fast Food'
       },

       {
           'recipe_name': 'Salt Lemon Rice',
           'ingredients': ['rice', 'salt', 'oil', 'lemon', 'turmeric'],
           'instructions': 'Mix cooked rice with lemon, salt, and tempered spices.',
           'category': 'Main Course', 'prep_time': '15 mins',
           'servings': '2', 'cuisine': 'Indian'
       },

       # ===================
       # CHIPS-BASED FUN RECIPES
       # ===================

       {
           'recipe_name': 'Chips Sandwich',
           'ingredients': ['bread', 'chips', 'butter'],
           'instructions': 'Apply butter on bread, add chips inside, press and eat.',
           'category': 'Snack', 'prep_time': '2 mins',
           'servings': '1', 'cuisine': 'Fusion'
       },

       {
           'recipe_name': 'Chips Chaat',
           'ingredients': ['chips', 'onion', 'tomato', 'salt', 'lemon', 'chili powder'],
           'instructions': 'Mix all ingredients, squeeze lemon and serve.',
           'category': 'Snack', 'prep_time': '5 mins',
           'servings': '1', 'cuisine': 'Indian'
       },

       {
           'recipe_name': 'Cheese Chips Melt',
           'ingredients': ['chips', 'cheese', 'salt'],
           'instructions': 'Layer chips, add cheese, microwave to melt.',
           'category': 'Snack', 'prep_time': '3 mins',
           'servings': '1', 'cuisine': 'Fusion'
       },

       # ===================
       # BREAKFAST RECIPES  
       # ===================

       {
           'recipe_name': 'Upma',
           'ingredients': ['rava', 'salt', 'oil', 'onion', 'water'],
           'instructions': 'Roast rava, cook with vegetables and water.',
           'category': 'Breakfast', 'prep_time': '15 mins',
           'servings': '2', 'cuisine': 'Indian'
       },

       {
           'recipe_name': 'Idli',
           'ingredients': ['rice', 'salt', 'urad dal'],
           'instructions': 'Steam the batter in molds.',
           'category': 'Breakfast', 'prep_time': '20 mins',
           'servings': '4', 'cuisine': 'Indian'
       },

       {
           'recipe_name': 'Bread Toast',
           'ingredients': ['bread', 'milk', 'sugar', 'eggs'],
           'instructions': 'Dip bread in milk-egg mixture, toast on pan.',
           'category': 'Breakfast', 'prep_time': '10 mins',
           'servings': '2', 'cuisine': 'Continental'
       },

       # ===================
       # CURRY & MAIN COURSE
       # ===================

       {
           'recipe_name': 'Vegetable Curry',
           'ingredients': ['oil', 'salt', 'potato', 'carrot', 'peas', 'onion', 'tomato'],
           'instructions': 'Cook vegetables with curry spices.',
           'category': 'Main Course', 'prep_time': '25 mins',
           'servings': '3', 'cuisine': 'Indian'
       },

       {
           'recipe_name': 'Tomato Rice',
           'ingredients': ['rice', 'tomato', 'onion', 'oil', 'salt'],
           'instructions': 'Cook tomatoes and spices, mix with cooked rice.',
           'category': 'Main Course', 'prep_time': '20 mins',
           'servings': '2', 'cuisine': 'Indian'
       },

       {
           'recipe_name': 'Egg Curry',
           'ingredients': ['eggs', 'onion', 'tomato', 'oil', 'salt'],
           'instructions': 'Make onion-tomato gravy, add boiled eggs.',
           'category': 'Main Course', 'prep_time': '25 mins',
           'servings': '3', 'cuisine': 'Indian'
       },

       # ===================
       # SWEETS
       # ===================

       {
           'recipe_name': 'Rice Kheer',
           'ingredients': ['milk', 'rice', 'sugar', 'cardamom'],
           'instructions': 'Cook rice in milk, add sugar and cardamom.',
           'category': 'Dessert', 'prep_time': '30 mins',
           'servings': '3', 'cuisine': 'Indian'
       },

       {
           'recipe_name': 'Sweet Pongal',
           'ingredients': ['rice', 'milk', 'jaggery', 'ghee'],
           'instructions': 'Cook rice with milk, add jaggery and ghee.',
           'category': 'Dessert', 'prep_time': '25 mins',
           'servings': '4', 'cuisine': 'Indian'
       },

       {
           'recipe_name': 'Fruit Milkshake',
           'ingredients': ['milk', 'banana', 'sugar'],
           'instructions': 'Blend all ingredients and serve chilled.',
           'category': 'Beverage', 'prep_time': '5 mins',
           'servings': '1', 'cuisine': 'Indian'
       },
       ]

def intelligent_recipe_matching(user_ingredients, all_recipes):
    recommendations = []
    user_ing_normalized = [ing.lower().strip() for ing in user_ingredients if ing]
    for recipe in all_recipes:
        recipe_ingredients = [ing.lower().strip() for ing in recipe.get('ingredients', [])]
        matched = []
        for user_ing in user_ing_normalized:
            for recipe_ing in recipe_ingredients:
                if (user_ing in recipe_ing or recipe_ing in user_ing or
                        user_ing + 's' == recipe_ing or user_ing == recipe_ing + 's' or
                        (user_ing in ['tomato', 'tomatoes'] and 'tomato' in recipe_ing) or
                        (user_ing in ['potato', 'potatoes'] and 'potato' in recipe_ing) or
                        (user_ing in ['onion', 'onions'] and 'onion' in recipe_ing)):
                    matched.append(recipe_ing)
                    break
        num_matched = len(set(matched))
        num_required = len(recipe_ingredients)
        match_percentage = (num_matched / num_required) * 100 if num_required > 0 else 0
        if match_percentage >= 20:
            recommendations.append({
                **recipe,
                'matched_count': num_matched,
                'total_ingredients': num_required,
                'match_percentage': round(match_percentage, 1),
                'missing_count': num_required - num_matched
            })
    recommendations.sort(key=lambda x: x['match_percentage'], reverse=True)
    return recommendations

def get_recipe_recommendations(conn, near_expiry_items):
    all_recipes = get_comprehensive_recipe_database()
    return intelligent_recipe_matching(near_expiry_items, all_recipes)[:20]

# ===========================
# UI STYLING (your same background & CSS)
# ===========================
def inject_custom_css():
    st.markdown("""
        <style>
        /* Full UI CSS — dark theme, animated boxes, and tab styling */
        .stApp, .stMarkdown, .stText, label, p, span, div, h1, h2, h3, h4, h5, h6 {
            color: #FFFFFF !important;
            font-weight: 600 !important;
        }

        .stApp {
            background-image: url("https://images.unsplash.com/photo-1610832958506-aa56368176cf?w=1920");
            background-size: cover;
            background-position: center;
            background-attachment: fixed;
        }

        .stApp::before {
            content: "";
            position: fixed;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            background: linear-gradient(135deg, rgba(0, 0, 0, 0.7), rgba(0, 50, 0, 0.7));
            z-index: -1;
        }

        [data-testid="stSidebar"] {
            background: linear-gradient(180deg, rgba(20, 20, 20, 0.95), rgba(0, 0, 0, 0.95)) !important;
            border-right: 2px solid #4CAF50;
        }

        .stTabs [data-baseweb="tab-panel"] {
            background: rgba(0, 0, 0, 0.85) !important;
            backdrop-filter: blur(20px);
            border-radius: 25px;
            padding: 30px;
            border: 3px solid #4CAF50;
            box-shadow: 0 10px 40px rgba(0, 0, 0, 0.8),
                        0 0 20px rgba(76, 175, 80, 0.4);
            animation: slideIn 0.5s ease-out;
        }

        @keyframes slideIn {
            from { opacity: 0; transform: translateY(30px); }
            to { opacity: 1; transform: translateY(0); }
        }

        .stTabs [data-baseweb="tab-list"] {
            gap: 10px;
            background: rgba(0, 0, 0, 0.7);
            padding: 15px;
            border-radius: 20px;
            backdrop-filter: blur(10px);
            border: 2px solid #4CAF50;
        }

        .stTabs [data-baseweb="tab"] {
            background: rgba(0, 0, 0, 0.6);
            color: #FFFFFF !important;
            border-radius: 15px;
            padding: 12px 24px;
            font-weight: 700;
            border: 2px solid transparent;
            transition: all 0.3s ease;
        }

        .stTabs [data-baseweb="tab"]:hover {
            background: rgba(76, 175, 80, 0.3);
            border: 2px solid #4CAF50;
            transform: translateY(-2px);
            box-shadow: 0 5px 15px rgba(76, 175, 80, 0.4);
        }

        .stTabs [aria-selected="true"] {
            background: linear-gradient(90deg, #4CAF50 0%, #45a049 100%) !important;
            border: 2px solid #FFFFFF;
            box-shadow: 0 5px 20px rgba(76, 175, 80, 0.6);
        }

        h1, h2, h3 {
            color: #FFFFFF !important;
            text-shadow: 0 0 20px rgba(255, 255, 255, 0.8),
                         0 0 30px rgba(76, 175, 80, 0.6);
            font-weight: 900 !important;
            margin-bottom: 20px;
        }

        .stForm {
            background: rgba(0, 0, 0, 0.9) !important;
            padding: 30px;
            border-radius: 20px;
            border: 3px solid #4CAF50;
            box-shadow: 0 8px 32px rgba(0, 0, 0, 0.9),
                        0 0 20px rgba(76, 175, 80, 0.4);
            animation: formAppear 0.6s ease-out;
            transition: all 0.3s ease;
        }

        .stTextInput > div > div > input,
        .stSelectbox > div > div > select,
        .stDateInput > div > div > input,
        .stTextArea textarea {
            background: rgba(0, 0, 0, 0.8) !important;
            color: #FFFFFF !important;
            border: 2px solid #4CAF50 !important;
            border-radius: 12px !important;
            padding: 12px !important;
            font-weight: 600 !important;
            transition: all 0.3s ease;
        }

        .stButton > button {
            background: linear-gradient(90deg, #4CAF50 0%, #45a049 100%) !important;
            color: #FFFFFF !important;
            border: none;
            border-radius: 15px;
            padding: 14px 32px;
            font-weight: 700;
            font-size: 16px;
            box-shadow: 0 5px 20px rgba(76, 175, 80, 0.5);
            transition: all 0.3s ease;
            animation: buttonPulse 2s infinite;
        }

        @keyframes buttonPulse {
            0%, 100% { box-shadow: 0 5px 20px rgba(76, 175, 80, 0.5); }
            50% { box-shadow: 0 5px 30px rgba(76, 175, 80, 0.8); }
        }

        .stDataFrame { background: rgba(0,0,0,0.9); border-radius: 15px; border: 2px solid #4CAF50; padding: 10px; }
        .stDataFrame table { color: #FFFFFF !important; }
        .stDataFrame th { background: rgba(76,175,80,0.3) !important; color: #FFFFFF !important; font-weight: 700 !important; }
        .stDataFrame td { background: rgba(0,0,0,0.6) !important; color: #FFFFFF !important; }

        [data-testid="stMetric"] { background: rgba(0,0,0,0.85); padding: 20px; border-radius: 15px; border: 2px solid #4CAF50; }
        [data-testid="stMetricValue"] { color: #4CAF50 !important; font-size: 36px !important; font-weight: 900 !important; }
        [data-testid="stMetricLabel"] { color: #FFFFFF !important; font-weight: 700 !important; }

        .stAlert { background: rgba(0,0,0,0.9) !important; color: #FFFFFF !important; border-radius: 15px; padding: 20px; }
        img { border-radius: 20px; border: 3px solid #4CAF50; box-shadow: 0 10px 40px rgba(0,0,0,0.8); }

        </style>
    """, unsafe_allow_html=True)

def create_animated_box(title, content, icon="📦"):
    st.markdown(f"""
        <div style="
            background: rgba(0, 0, 0, 0.85);
            padding: 25px;
            border-radius: 20px;
            border: 3px solid #4CAF50;
            margin: 15px 0;
            box-shadow: 0 10px 30px rgba(0, 0, 0, 0.8);
        ">
            <h3 style="color: #FFFFFF; margin: 0 0 15px 0;">
                {icon} {title}
            </h3>
            <p style="color: #FFFFFF; margin: 0; font-weight: 600;">
                {content}
            </p>
        </div>
    """, unsafe_allow_html=True)

# Small DB helper
def mark_item_consumed(conn, item_id):
    delete_food_item(conn, item_id)

# ===========================
# MAIN APP (UI)
# ===========================
def main():
    st.set_page_config(page_title="🍎 Food Waste Management", page_icon="🍎", layout="wide")
    inject_custom_css()
    conn = init_database()

    if 'user_id' not in st.session_state:
        st.session_state.user_id = None
    if 'username' not in st.session_state:
        st.session_state.username = None
    if 'role' not in st.session_state:
        st.session_state.role = None

    # SIDEBAR
    with st.sidebar:
        st.title("🔐 Authentication")
        if st.session_state.user_id is None:
            auth_choice = st.radio("Select:", ["Login", "Sign Up"])
            username = st.text_input("Username")
            password = st.text_input("Password", type="password")
            if auth_choice == "Login":
                if st.button("🔑 Login"):
                    user_data = authenticate_user(conn, username, password)
                    if user_data:
                        st.session_state.user_id = user_data['id']
                        st.session_state.username = username
                        st.session_state.role = user_data['role']
                        st.success(f"✅ Welcome {username}!")
                        st.rerun()
                    else:
                        st.error("❌ Invalid credentials")
            else:
                mobile = st.text_input("📱 Mobile (optional)", placeholder="+911234567890")
                email = st.text_input("📧 Email (optional)", placeholder="your@email.com")
                if st.button("📝 Sign Up"):
                    if len(password) < 6:
                        st.error("Password must be 6+ characters")
                    elif create_user(conn, username, password, mobile, email, 'user'):
                        st.success("✅ Account created! Please login.")
                    else:
                        st.error("❌ Username exists")
        else:
            if st.session_state.role == 'admin':
                st.success(f"👤 **Founder Access**")
            else:
                st.success(f"👤 **User:** {st.session_state.username}")
            if st.button("🚪 Logout"):
                st.session_state.user_id = None
                st.session_state.username = None
                st.session_state.role = None
                st.rerun()

    # MAIN SCREEN
    if st.session_state.user_id and st.session_state.role == 'admin':
        st.title("🔧 Founder Dashboard")
        tabs = st.tabs(["📊 Dashboard", "👥 Users", "📦 Inventory"])
        with tabs[0]:
            st.header("📊 System Overview")
            create_animated_box("Welcome Founder!", "Full access to system management.", "👑")
            col1, col2, col3 = st.columns(3)
            users_df = get_all_users(conn)
            all_inv = get_all_inventory(conn)
            with col1:
                st.metric("👥 Total Users", len(users_df))
            with col2:
                st.metric("📦 Total Items", len(all_inv))
            with col3:
                today = datetime.now().date()
                try:
                    expiring = sum(1 for date in all_inv['expiry_date'] if (datetime.strptime(date, '%Y-%m-%d').date() - today).days <= 7)
                except Exception:
                    expiring = 0
                st.metric("⏰ Expiring Soon", expiring)
            if not all_inv.empty:
                st.subheader("📈 Category Distribution")
                st.bar_chart(all_inv['category'].value_counts())
        with tabs[1]:
            st.header("👥 User Management")
            users_df = get_all_users(conn)
            if not users_df.empty:
                st.dataframe(users_df, use_container_width=True)
                user_to_delete = st.selectbox("Delete user:", users_df[users_df['username'] != 'founder']['username'].tolist())
                if st.button("🗑️ Delete User"):
                    user_id = users_df[users_df['username'] == user_to_delete]['id'].values[0]
                    delete_user(conn, user_id)
                    st.success("Deleted!")
                    st.rerun()
        with tabs[2]:
            st.header("📦 All Inventory")
            all_inv = get_all_inventory(conn)
            if not all_inv.empty:
                st.dataframe(all_inv, use_container_width=True)

    elif st.session_state.user_id and st.session_state.role == 'user':
        st.title("🍎 Smart Food Waste Management")
        tabs = st.tabs(["📸 Scanner", "📦 Inventory", "🔔 Alerts & Actions", "📱 Notifications", "🍳 Recipes"])

        # Scanner tab
        with tabs[0]:
            st.header("📸 Scan Food Products")
            col1, col2 = st.columns(2)
            with col1:
                uploaded_file = st.file_uploader("Upload product image", type=['jpg', 'jpeg', 'png'], key="upload1")
            if uploaded_file:
                image = Image.open(uploaded_file)
                st.image(image, use_container_width=True)
                if st.button("🔍 Extract Information"):
                    with st.spinner("🔄 Processing with advanced OCR..."):
                        ocr_text, results = extract_text_from_image(image)
                        product_info = extract_product_info(ocr_text)
                        expiry_date = extract_expiry_date(ocr_text)
                        st.session_state.ocr_result = {
                            'product_name': product_info['product_name'],
                            'expiry_date': expiry_date,
                            'full_text': ocr_text
                        }
                        st.success("✅ OCR Complete!")

            with col2:
                if 'ocr_result' in st.session_state:
                    result = st.session_state.ocr_result
                    st.subheader("✨ Extracted Information")
                    create_animated_box("OCR Processing Complete!", "Review and add to inventory.", "✅")
                    with st.expander("📄 View OCR Text"):
                        st.text_area("", result['full_text'], height=150)
                    st.write("**🏷️ Product:**", result['product_name'])
                    if result['expiry_date']:
                        st.success(f"**📅 Expiry:** {result['expiry_date']}")
                        try:
                            if isinstance(result['expiry_date'], datetime):
                                days_left = (result['expiry_date'].date() - datetime.now().date()).days
                            elif isinstance(result['expiry_date'], (str,)):
                                parsed = parse_date_string(result['expiry_date'])
                                days_left = (parsed - datetime.now().date()).days if parsed else None
                            else:
                                days_left = None
                            if days_left is not None:
                                if days_left > 0:
                                    st.info(f"⏰ {days_left} days remaining")
                                else:
                                    st.error("⚠️ Expired!")
                        except Exception:
                            pass
                    else:
                        st.warning("⚠️ Date not detected")
                        st.info("💡 Tips: Good lighting, clear label, flat packaging.")
                    with st.form("add_form"):
                        st.markdown("### ➕ Add to Inventory")
                        st.markdown("---")
                        product_name = st.text_input("🏷️ Product Name", value=result['product_name'])
                        expiry_date_input = st.date_input("📅 Expiry Date",
                                                         value=result['expiry_date'] if result['expiry_date'] else datetime.now().date())
                        colA, colB = st.columns(2)
                        with colA:
                            quantity = st.text_input("📊 Quantity", "1")
                        with colB:
                            category = st.selectbox("📁 Category",
                                                    ["Dairy", "Fruits", "Vegetables", "Meat", "Bakery", "Beverages",
                                                     "Snacks", "Other"])
                        st.markdown("---")
                        submitted = st.form_submit_button("💾 Add to Inventory")
                        if submitted:
                            add_food_item(conn, st.session_state.user_id, product_name, expiry_date_input, quantity, category)
                            st.success("✅ Item added to inventory!")
                            del st.session_state.ocr_result
                            st.rerun()

        # Inventory tab
        with tabs[1]:
            st.header("📦 My Inventory")
            inventory_df = get_user_inventory(conn, st.session_state.user_id)
            if not inventory_df.empty:
                st.dataframe(inventory_df, use_container_width=True)
                st.subheader("🗑️ Remove Item")
                item_to_delete = st.selectbox("Select item:", inventory_df['product_name'].tolist())
                if st.button("🗑️ Delete"):
                    item_id = inventory_df[inventory_df['product_name'] == item_to_delete]['id'].values[0]
                    delete_food_item(conn, item_id)
                    st.success("Deleted!")
                    st.rerun()
                col1, col2, col3 = st.columns(3)
                with col1:
                    st.metric("🎯 Total Items", len(inventory_df))
                with col2:
                    today = datetime.now().date()
                    try:
                        expiring = sum(1 for date in inventory_df['expiry_date'] if (datetime.strptime(date, '%Y-%m-%d').date() - today).days <= 7)
                    except Exception:
                        expiring = 0
                    st.metric("⏰ Expiring Soon", expiring)
                with col3:
                    st.metric("📁 Categories", inventory_df['category'].nunique())
            else:
                create_animated_box("Your Inventory is Empty", "Start by scanning food products in the OCR Scanner tab.", "📦")

        # Alerts & Actions tab
        with tabs[2]:   # Alerts & Recipes Tab
            st.header("🔔 Expiry Alerts & Recipe Recommendations")
            inventory_df = get_user_inventory(conn, st.session_state.user_id)
            alerts = check_expiry_alerts(inventory_df)
            near_expiry_items = [a['item'] for a in alerts if a['days'] <= 7]
            if near_expiry_items:
                st.error(f"🚨 {len(near_expiry_items)} items expiring in ≤7 days!")
                col1, col2 = st.columns([3, 1])
                with col1:
                    st.subheader("⚠️ Items Expiring Soon")
                    for item in near_expiry_items:
                        st.warning(f"• {item}")
                recipe_recs = get_recipe_recommendations(conn, near_expiry_items)
                with col2:
                    st.metric("Recipes Found", len(recipe_recs))
                st.subheader("🍳 Top Recipe Matches")
                for i, rec in enumerate(recipe_recs[:6], 1):
                    with st.expander(f"{i}. {rec['recipe_name']} ({rec['match_percentage']}% match)"):
                        st.write(f"**Category:** {rec.get('category', 'N/A')} | **Cuisine:** {rec.get('cuisine', 'N/A')}")
                        st.write(f"**Ingredients Available:** {rec['matched_count']} / {rec['total_ingredients']}")
                        st.write(f"**All Ingredients:** {', '.join(rec['ingredients'])}")
                        st.write(f"**Instructions:** {rec.get('instructions', 'No steps available.')}")
                # Email Notification Section
                st.subheader("📧 Send Notification")
                mobile, email = get_user_contact(conn, st.session_state.user_id)
                col1, col2 = st.columns(2)
                with col1:
                    st.info(f"**Email:** {email or 'Not Set'}")
                with col2:
                    if st.button("🚀 Send Expiry + Recipes Email", use_container_width=True):
                        if email:
                            email_html = create_email_html(alerts, st.session_state.username)
                            success, msg = send_email_notification(
                                email,
                                f"🚨 {len(near_expiry_items)} Items Expiring + Recipes",
                                email_html
                            )
                            if success:
                                st.success("✅ Email sent with recipe suggestions!")
                                st.balloons()
                                # update last_emailed for these items
                                try:
                                    cur = conn.cursor()
                                    today = datetime.now().date().strftime('%Y-%m-%d')
                                    for a in alerts:
                                        cur.execute("UPDATE food_items SET last_emailed=? WHERE id=?", (today, int(a['id'])))
                                    conn.commit()
                                except Exception:
                                    pass
                            else:
                                st.error(f"❌ Email failed: {msg}")
                        else:
                            st.warning("⚠️ Please set your email in the Notifications tab.")
            else:
                st.success("🎉 No items expiring within 7 days!")
                st.info("Scan or add more items to view smart recipe recommendations.")

        # Notifications tab
        with tabs[3]:
            st.header("📱 Notification Settings")
            mobile, email = get_user_contact(conn, st.session_state.user_id)
            create_animated_box("Automatic Notifications", "Set up mobile & email to receive alerts.", "📲")
            with st.form("notification_form"):
                new_mobile = st.text_input("📱 Mobile", value=mobile if mobile else "", placeholder="+911234567890")
                new_email = st.text_input("📧 Email", value=email if email else "", placeholder="your@email.com")
                if st.form_submit_button("💾 Save"):
                    update_user_contact(conn, st.session_state.user_id, new_mobile, new_email)
                    st.success("✅ Saved!")
                    st.rerun()
            col1, col2 = st.columns(2)
            with col1:
                if st.button("📧 Test Email"):
                    _, email = get_user_contact(conn, st.session_state.user_id)
                    if email:
                        inv = get_user_inventory(conn, st.session_state.user_id)
                        alerts = check_expiry_alerts(inv)
                        if alerts:
                            html = create_email_html(alerts, st.session_state.username)
                            ok, msg = send_email_notification(email, "🔔 Test Alert", html)
                            if ok:
                                st.success("✅ Email sent")
                            else:
                                st.error(msg)
                        else:
                            st.info("No alerts to send")
                    else:
                        st.warning("Add email first")
            with col2:
                if st.button("📱 Test SMS"):
                    mobile, _ = get_user_contact(conn, st.session_state.user_id)
                    if mobile:
                        inv = get_user_inventory(conn, st.session_state.user_id)
                        alerts = check_expiry_alerts(inv)
                        if alerts:
                            ok, msg = send_sms_notification(mobile, "Food expiry test SMS")
                            st.success(msg)
                        else:
                            st.info("No alerts")
                    else:
                        st.warning("Add mobile first")

        # Recipes tab
        with tabs[4]:
            st.header("🍳 Recipe Recommendations")
            inventory_df = get_user_inventory(conn, st.session_state.user_id)
            if inventory_df is None or inventory_df.empty:
                st.info("📦 Empty! Scan products first.")
            else:
                alerts = check_expiry_alerts(inventory_df)
                near_expiry = [alert['item'] for alert in alerts if alert['days'] <= 7]
                all_items = inventory_df['product_name'].tolist()
                rec_tab1, rec_tab2 = st.tabs(["🔥 Expiring Soon", "📋 All Items"])
                with rec_tab1:
                    if near_expiry:
                        st.warning(f"⏰ **{len(near_expiry)} expiring:** {', '.join(near_expiry)}")
                        recommendations = get_recipe_recommendations(conn, near_expiry)
                        if recommendations:
                            st.success(f"✨ **{len(recommendations)} recipes found!**")
                            for i, recipe in enumerate(recommendations, 1):
                                with st.expander(f"{i}. {recipe['recipe_name']} - {recipe['match_percentage']}% match"):
                                    col1, col2 = st.columns([1, 2])
                                    with col1:
                                        st.write(f"**Category:** {recipe.get('category','N/A')}")
                                        st.write(f"**Time:** {recipe.get('prep_time')}")
                                        st.progress(recipe['match_percentage'] / 100)
                                    with col2:
                                        st.info(recipe.get('instructions'))
                        else:
                            create_animated_box("No Recipe Matches Found", "Try adding common items like rice or vegetables.", "🔍")
                    else:
                        st.success("✅ Nothing expiring soon!")
                        st.balloons()
                with rec_tab2:
                    st.info(f"📦 **{len(all_items)} items:** {', '.join(all_items)}")
                    all_recommendations = get_recipe_recommendations(conn, all_items)
                    if all_recommendations:
                        st.success(f"🍽️ **{len(all_recommendations)} recipes!**")
                        for i, recipe in enumerate(all_recommendations, 1):
                            with st.expander(f"{i}. {recipe['recipe_name']} ({recipe['match_percentage']}%)"):
                                col1, col2 = st.columns([1, 2])
                                with col1:
                                    st.write(f"**Category:** {recipe.get('category')}")
                                    st.write(f"**Time:** {recipe.get('prep_time')}")
                                    st.progress(recipe['match_percentage'] / 100)
                                with col2:
                                    st.info(recipe.get('instructions'))
    else:
        st.title("🍎 Smart Food Waste Management System")
        st.markdown("""
            <h2 style='color: #FFFFFF; text-align: center;'>AI-Powered Food Expiry Tracking & Recipe Recommendation</h2>
            <p style='color: #FFFFFF;'>Reduce food waste with intelligent tracking, automatic alerts, and recipe suggestions.</p>
        """, unsafe_allow_html=True)
        st.markdown("### 🌟 Key Features")
        col1, col2, col3 = st.columns(3)
        with col1:
            create_animated_box("OCR Scanner", "Extract expiry dates from product images using Tesseract OCR.", "📸")
        with col2:
            create_animated_box("Smart Alerts", "Email & SMS alerts when items are expiring.", "🔔")
        with col3:
            create_animated_box("Recipe AI", "Get recipe suggestions for expiring ingredients.", "🍳")

if __name__ == "__main__":
    main()
