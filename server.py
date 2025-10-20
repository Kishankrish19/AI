import sqlite3
import os
import hashlib
import json
from flask import Flask, request, jsonify, g, send_from_directory, redirect, url_for, Response, stream_with_context
from flask_cors import CORS
import requests
import time

# --- CONFIGURATION ---
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
MODEL_NAME = "qwen2.5-coder:latest"
DATABASE_NAME = "coder_chat.db"
SECRET_KEY = "super_secret_key_change_me" 

# --- FLASK APP SETUP ---
app = Flask(__name__, static_folder='.', static_url_path='')
CORS(app) 

# --- DATABASE UTILITIES ---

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

def init_db():
    """Initializes the new database schema for multi-conversation support."""
    with app.app_context():
        db = get_db()
        cursor = db.cursor()
        
        # 1. Users table (unchanged)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                session_token TEXT
            )
        """)
        
        # 2. Conversations table (NEW)
        # This stores the list of chats for the sidebar
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                convo_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
        """)
        
        # 3. Messages table (REPLACES chat_sessions)
        # This stores the actual messages for each conversation
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                message_id INTEGER PRIMARY KEY AUTOINCREMENT,
                convo_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                FOREIGN KEY (convo_id) REFERENCES conversations (convo_id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
        """)
        
        # Drop the old table if it exists
        cursor.execute("DROP TABLE IF EXISTS chat_sessions")
        
        db.commit()
    print("Database initialized with multi-conversation schema.")

# Password hashing utility (unchanged)
def hash_password(password):
    return hashlib.sha256(password.encode('utf-8')).hexdigest()

# --- AUTH ENDPOINTS (Unchanged) ---

@app.route('/signup', methods=['POST'])
def signup():
    data = request.json
    email = data.get('email')
    password = data.get('password')
    if not email or not password:
        return jsonify({"error": "Email and password are required"}), 400
    db = get_db()
    cursor = db.cursor()
    try:
        password_hash = hash_password(password)
        cursor.execute("INSERT INTO users (email, password_hash) VALUES (?, ?)", (email, password_hash))
        db.commit()
        return jsonify({"message": "User created successfully. Please log in."}), 201
    except sqlite3.IntegrityError:
        return jsonify({"error": "This email is already registered."}), 409
    except Exception as e:
        print(f"Signup error: {e}")
        return jsonify({"error": "An internal error occurred."}), 500

@app.route('/login', methods=['POST'])
def login():
    data = request.json
    email = data.get('email')
    password = data.get('password')
    if not email or not password:
        return jsonify({"error": "Email and password are required"}), 400
    db = get_db()
    cursor = db.cursor()
    password_hash = hash_password(password)
    user_data = cursor.execute("SELECT user_id, email FROM users WHERE email = ? AND password_hash = ?", (email, password_hash)).fetchone()
    if user_data:
        token = str(user_data['user_id']) 
        return jsonify({
            "token": token,
            "user_id": user_data['user_id'],
            "email": user_data['email']
        }), 200
    else:
        return jsonify({"error": "Invalid email or password."}), 401

# --- CHAT & CONVERSATION ENDPOINTS (All New or Modified) ---

def authenticate_user(token):
    """Helper function to validate token and get user_id."""
    try:
        user_id = int(token)
        db = get_db()
        user = db.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if user:
            return user_id
    except (ValueError, TypeError):
        pass
    return None

@app.route('/conversations', methods=['GET'])
def get_conversations():
    """Get the list of conversations for the sidebar."""
    user_token = request.args.get('token')
    user_id = authenticate_user(user_token)
    if not user_id:
        return jsonify({"error": "Invalid or missing user token"}), 401
    
    db = get_db()
    convos = db.execute(
        "SELECT convo_id, title FROM conversations WHERE user_id = ? ORDER BY created_at DESC",
        (user_id,)
    ).fetchall()
    
    return jsonify({"conversations": [dict(row) for row in convos]}), 200

@app.route('/messages', methods=['GET'])
def get_messages():
    """Get all messages for a specific conversation."""
    user_token = request.args.get('token')
    convo_id = request.args.get('convo_id')
    user_id = authenticate_user(user_token)
    
    if not user_id:
        return jsonify({"error": "Invalid or missing user token"}), 401
    if not convo_id:
        return jsonify({"error": "Missing convo_id"}), 400
        
    db = get_db()
    messages = db.execute(
        "SELECT role, content FROM messages WHERE user_id = ? AND convo_id = ? ORDER BY timestamp ASC",
        (user_id, convo_id)
    ).fetchall()
    
    return jsonify({"history": [dict(row) for row in messages]}), 200

@app.route('/chat', methods=['POST'])
def chat_completion():
    data = request.json
    prompt = data.get('prompt')
    user_token = data.get('token')
    convo_id = data.get('convo_id') # This can be null for a new chat
    
    user_id = authenticate_user(user_token)
    if not user_id:
        return jsonify({"error": "Invalid or missing user token"}), 401
    if not prompt:
        return jsonify({"error": "Prompt is required"}), 400
        
    def stream_generator():
        db_gen = get_db()
        cursor_gen = db_gen.cursor()
        current_convo_id = convo_id
        
        try:
            # 1. Handle Conversation Creation
            if not current_convo_id:
                # Create a new conversation
                title = prompt[:40] + "..." if len(prompt) > 40 else prompt
                timestamp = int(time.time() * 1000)
                
                cursor_gen.execute(
                    "INSERT INTO conversations (user_id, title, created_at) VALUES (?, ?, ?)",
                    (user_id, title, timestamp)
                )
                current_convo_id = cursor_gen.lastrowid
                db_gen.commit()
                
                # Send a special "init" message to the client
                init_data = {"type": "init", "convo_id": current_convo_id, "title": title}
                yield json.dumps(init_data) + '\n'
            
            # 2. Save User's Prompt
            timestamp = int(time.time() * 1000)
            cursor_gen.execute(
                "INSERT INTO messages (convo_id, user_id, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
                (current_convo_id, user_id, 'user', prompt, timestamp)
            )
            db_gen.commit()

            # 3. Load Chat History for Ollama
            history_rows = cursor_gen.execute(
                "SELECT role, content FROM messages WHERE convo_id = ? ORDER BY timestamp ASC LIMIT 20", 
                (current_convo_id,)
            ).fetchall()
            messages = [{"role": row['role'], "content": row['content']} for row in history_rows]

            ollama_payload = {
                "model": MODEL_NAME,
                "messages": messages,
                "stream": True
            }

            # 4. Call Ollama and Stream Response
            full_ai_response = ""
            response = requests.post(f"{OLLAMA_HOST}/api/chat", json=ollama_payload, stream=True)
            response.raise_for_status()
            
            for line in response.iter_lines():
                if line:
                    chunk_str = line.decode('utf-8')
                    chunk_json = json.loads(chunk_str)
                    
                    content = chunk_json.get('message', {}).get('content', '')
                    full_ai_response += content
                    
                    # Send a "chunk" message to the client
                    chunk_data = {"type": "chunk", "content": content}
                    yield json.dumps(chunk_data) + '\n'
                    
                    if chunk_json.get('done', False):
                        break
            
            # 5. Save Full AI Response to DB
            if full_ai_response:
                timestamp_ai = int(time.time() * 1000)
                cursor_gen.execute(
                    "INSERT INTO messages (convo_id, user_id, role, content, timestamp) VALUES (?, ?, ?, ?, ?)", 
                    (current_convo_id, user_id, 'assistant', full_ai_response, timestamp_ai)
                )
                db_gen.commit()
        
        except requests.exceptions.RequestException as e:
            print(f"Ollama connection error: {e}")
            error_chunk = {"type": "error", "error": f"Ollama connection error. Ensure Ollama is running at {OLLAMA_HOST}."}
            yield json.dumps(error_chunk) + '\n'
        except Exception as e:
            print(f"Stream processing error: {e}")
            error_chunk = {"type": "error", "error": "An internal server error occurred during streaming."}
            yield json.dumps(error_chunk) + '\n'

    return Response(stream_with_context(stream_generator()), mimetype='application/x-ndjson')


# --- HTML Serving Endpoints (Unchanged) ---

@app.route('/')
def index_redirect():
    # Now redirect to index.html (the main chat app) if logged in,
    # but we can't check that here easily. Let's just point to login.
    return redirect(url_for('serve_html', filename='login.html'))

@app.route('/<path:filename>')
def serve_html(filename):
    # This route serves login.html, signup.html, and index.html
    return send_from_directory('.', filename)

if __name__ == '__main__':
    init_db() # This will wipe your old db!
    app.run(host='0.0.0.0', port=5000, debug=True)