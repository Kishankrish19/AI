import sqlite3
import os
import hashlib
from flask import Flask, request, jsonify, g, send_from_directory, abort, Response
from flask_cors import CORS
import time

# --- CONFIGURATION ---
DATABASE_NAME = "coder_chat.db"
# WARNING: Hardcoded admin credentials. DO NOT use in production.
ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "Suspicious@1234" # Change this!
# Use a simple, non-guessable token for the session
ADMIN_TOKEN = "admin_session_token_xyz_987" 

# --- FLASK APP SETUP ---
app = Flask(__name__, static_folder='.', static_url_path='')
CORS(app) 

# --- DATABASE UTILITIES (Copied from main server) ---

def get_db():
    db = getattr(g, '_database', None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE_NAME)
        db.row_factory = sqlite3.Row
    return db

@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, '_database', None)
    if db is not None:
        db.close()

# Password hashing utility (to set new passwords)
def hash_password(password):
    return hashlib.sha256(password.encode('utf-8')).hexdigest()

# --- ADMIN AUTH ---

def check_admin_token():
    """Decorator to protect admin routes."""
    auth_header = request.headers.get('Authorization')
    if not auth_header or auth_header != f"Bearer {ADMIN_TOKEN}":
        abort(401, description="Unauthorized")

@app.route('/admin-login', methods=['POST'])
def admin_login():
    data = request.json
    username = data.get('username')
    password = data.get('password')
    
    if username == ADMIN_USERNAME and password == ADMIN_PASSWORD:
        return jsonify({"message": "Login successful", "token": ADMIN_TOKEN}), 200
    else:
        return jsonify({"error": "Invalid credentials"}), 401

# --- ADMIN API ENDPOINTS ---

@app.route('/admin/users', methods=['GET'])
def get_all_users():
    check_admin_token()
    db = get_db()
    users = db.execute("""
        SELECT 
            u.user_id, 
            u.email, 
            u.password_hash,
            (SELECT COUNT(*) FROM conversations c WHERE c.user_id = u.user_id) as convo_count,
            (SELECT MAX(m.timestamp) FROM messages m WHERE m.user_id = u.user_id) as last_active
        FROM users u
        ORDER BY u.user_id
    """).fetchall()
    return jsonify({"users": [dict(row) for row in users]}), 200

@app.route('/admin/conversations', methods=['GET'])
def get_user_conversations():
    check_admin_token()
    user_id = request.args.get('user_id')
    if not user_id:
        return jsonify({"error": "user_id is required"}), 400
    
    db = get_db()
    convos = db.execute(
        "SELECT convo_id, title, created_at FROM conversations WHERE user_id = ? ORDER BY created_at DESC",
        (user_id,)
    ).fetchall()
    return jsonify({"conversations": [dict(row) for row in convos]}), 200

@app.route('/admin/messages', methods=['GET'])
def get_convo_messages():
    check_admin_token()
    convo_id = request.args.get('convo_id')
    if not convo_id:
        return jsonify({"error": "convo_id is required"}), 400
        
    db = get_db()
    messages = db.execute(
        "SELECT role, content, timestamp FROM messages WHERE convo_id = ? ORDER BY timestamp ASC",
        (convo_id,)
    ).fetchall()
    return jsonify({"messages": [dict(row) for row in messages]}), 200

@app.route('/admin/update-user', methods=['PUT'])
def update_user():
    check_admin_token()
    data = request.json
    user_id = data.get('user_id')
    new_email = data.get('email')
    new_password = data.get('password')
    
    if not user_id:
        return jsonify({"error": "user_id is required"}), 400

    db = get_db()
    cursor = db.cursor()
    
    try:
        if new_email:
            cursor.execute("UPDATE users SET email = ? WHERE user_id = ?", (new_email, user_id))
        
        if new_password:
            new_hash = hash_password(new_password)
            cursor.execute("UPDATE users SET password_hash = ? WHERE user_id = ?", (new_hash, user_id))
            
        db.commit()
        return jsonify({"message": f"User {user_id} updated successfully"}), 200
        
    except sqlite3.IntegrityError:
        db.rollback()
        return jsonify({"error": "Email already exists"}), 409
    except Exception as e:
        db.rollback()
        print(f"Error updating user: {e}")
        return jsonify({"error": "An internal error occurred"}), 500

@app.route('/admin/delete-user', methods=['DELETE'])
def delete_user():
    check_admin_token()
    user_id = request.json.get('user_id')
    if not user_id:
        return jsonify({"error": "user_id is required"}), 400
    
    db = get_db()
    cursor = db.cursor()
    
    # We must delete in order because the main DB doesn't have ON DELETE CASCADE
    # This is a transaction, so if one part fails, it all rolls back.
    try:
        # 1. Get all convo_ids for the user
        convo_ids = [row['convo_id'] for row in cursor.execute("SELECT convo_id FROM conversations WHERE user_id = ?", (user_id,)).fetchall()]
        
        if convo_ids:
            # 2. Delete all messages from those conversations
            id_placeholders = ','.join('?' for _ in convo_ids)
            cursor.execute(f"DELETE FROM messages WHERE convo_id IN ({id_placeholders})", convo_ids)

        # 3. Delete all conversations
        cursor.execute("DELETE FROM conversations WHERE user_id = ?", (user_id,))
        
        # 4. Delete the user
        cursor.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        
        db.commit()
        return jsonify({"message": f"User {user_id} and all their data has been deleted."}), 200
    
    except Exception as e:
        db.rollback()
        print(f"Error deleting user: {e}")
        return jsonify({"error": "An internal error occurred during deletion."}), 500

# --- HTML Serving ---

@app.route('/admin')
def admin_page():
    return send_from_directory('.', 'admin.html')

if __name__ == '__main__':
    print("--- Admin Server ---")
    print("WARNING: This server is for administrative purposes only.")
    print("DO NOT expose this server to the public internet.")
    print(f"Admin username: {ADMIN_USERNAME}")
    print(f"Admin password: {ADMIN_PASSWORD}")
    print("Running on http://localhost:5001")
    app.run(host='0.0.0.0', port=5001, debug=True)