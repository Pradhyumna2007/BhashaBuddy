import os, re, tempfile, subprocess, json
import requests
from flask import Flask, jsonify, request
from flask_cors import CORS
from gtts import gTTS
from database import init_db, connection, dashboard_data

app = Flask(__name__)
CORS(app)
app.config['MAX_CONTENT_LENGTH'] = 15 * 1024 * 1024
model = None


def whisper_model():
    global model
    if model is None:
        from faster_whisper import WhisperModel
        model = WhisperModel(os.getenv('WHISPER_MODEL', 'medium'),
                             device=os.getenv('WHISPER_DEVICE', 'cpu'),
                             compute_type=os.getenv('WHISPER_COMPUTE_TYPE', 'int8'))
    return model


def parse_amount(text):
    found = re.search(r'(?:₹|rs\.?\s*)?([0-9][0-9,]*(?:\.\d{1,2})?)', text, re.I)
    if not found:
        # Common spoken number words in English/Hindi/Telugu are intentionally not guessed.
        return None
    return float(found.group(1).replace(',', ''))


def get_customers():
    with connection() as db:
        return [r['name'] for r in db.execute('SELECT name FROM customers ORDER BY LENGTH(name) DESC').fetchall()]


def norm_text(value):
    # Normalize Unicode and whitespace without changing the customer's original script.
    import unicodedata
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFC', value or '')).strip()


TELUGU_CONS = {'క':'k','ఖ':'kh','గ':'g','ఘ':'gh','చ':'ch','ఛ':'chh','జ':'j','ఝ':'jh','ట':'t','ఠ':'th','డ':'d','ఢ':'dh','ణ':'n','త':'t','థ':'th','ద':'d','ధ':'dh','న':'n','ప':'p','ఫ':'ph','బ':'b','భ':'bh','మ':'m','య':'y','ర':'r','ల':'l','వ':'v','శ':'sh','ష':'sh','స':'s','హ':'h','ళ':'l','ఱ':'r'}
TELUGU_VOWELS = {'అ':'a','ఆ':'aa','ఇ':'i','ఈ':'i','ఉ':'u','ఊ':'u','ఋ':'ru','ఎ':'e','ఏ':'e','ఐ':'ai','ఒ':'o','ఓ':'o','ఔ':'au'}
TELUGU_SIGNS = {'ా':'a','ి':'i','ీ':'i','ు':'u','ూ':'u','ృ':'ru','ె':'e','ే':'e','ై':'ai','ొ':'o','ో':'o','ౌ':'au'}
HINDI_CONS = {'क':'k','ख':'kh','ग':'g','घ':'gh','च':'ch','छ':'chh','ज':'j','झ':'jh','ट':'t','ठ':'th','ड':'d','ढ':'dh','ण':'n','त':'t','थ':'th','द':'d','ध':'dh','न':'n','प':'p','फ':'ph','ब':'b','भ':'bh','म':'m','य':'y','र':'r','ल':'l','व':'v','श':'sh','ष':'sh','स':'s','ह':'h'}
HINDI_VOWELS = {'अ':'a','आ':'aa','इ':'i','ई':'i','उ':'u','ऊ':'u','ऋ':'ri','ए':'e','ऐ':'ai','ओ':'o','औ':'au'}
HINDI_SIGNS = {'ा':'a','ि':'i','ी':'i','ु':'u','ू':'u','ृ':'ri','े':'e','ै':'ai','ो':'o','ौ':'au'}
def transliterate_name(value):
    import unicodedata
    value=unicodedata.normalize('NFC', value or '').lower(); out=[]
    for ch in value:
        if ch in TELUGU_CONS or ch in HINDI_CONS: out.append((TELUGU_CONS.get(ch) or HINDI_CONS.get(ch))+'a')
        elif ch in TELUGU_VOWELS: out.append(TELUGU_VOWELS[ch])
        elif ch in HINDI_VOWELS: out.append(HINDI_VOWELS[ch])
        elif ch in TELUGU_SIGNS or ch in HINDI_SIGNS:
            if out and out[-1].endswith('a'): out[-1]=out[-1][:-1]
            out.append(TELUGU_SIGNS.get(ch) or HINDI_SIGNS.get(ch))
        elif ch in ('్','्'):
            if out and out[-1].endswith('a'): out[-1]=out[-1][:-1]
        elif ch in ('ం','ं'): out.append('m')
        elif ch.isascii() and ch.isalnum(): out.append(ch)
    if out and out[-1].endswith('a'): out[-1]=out[-1][:-1]
    return re.sub(r'[^a-z0-9]','', ''.join(out))
def match_customer(text, rows):
    import unicodedata
    q=unicodedata.normalize('NFC', text or '').casefold(); qlatin=transliterate_name(q)
    for row in rows:
        name=row['name'] if hasattr(row,'keys') else row
        if unicodedata.normalize('NFC',name).casefold() in q: return row
    for row in rows:
        name=row['name'] if hasattr(row,'keys') else row; key=transliterate_name(name)
        if len(key)>=3 and key in qlatin: return row
    # Common Telugu and Devanagari spelling of Ramesh maps to the Latin account name.
    if 'ramesh' in qlatin or 'రమేష్' in q or 'रमेश' in q:
        for row in rows:
            name=row['name'] if hasattr(row,'keys') else row
            if name.casefold()=='ramesh': return row
    return None

def parse_transaction(text):
    """Conservative multilingual transaction parser. Money direction is from shopkeeper POV."""
    raw = norm_text(text)
    if not raw:
        return {'ok': False, 'error': 'Please say or type a transaction.'}
    low = raw.lower()
    # A purchase intention is not a customer transaction. Route it to the restock list.
    restock_terms = ['need to buy', 'have to buy', 'should buy', 'want to buy', 'need to purchase', 'want to purchase', 'add to purchase list', 'buy more', 'खरीदना है', 'खरीदना', 'मुझे खरीदना', 'కొనాలి', 'కొనవలెను', 'కొనాలి', 'తీసుకురావాలి']
    if any(term in low for term in restock_terms):
        name = raw
        for term in restock_terms:
            name = re.sub(re.escape(term), '', name, flags=re.I)
        name = re.sub(r'^[\s,.:;-]+|[\s,.:;-]+$', '', name)
        qty_match = re.search(r'([0-9]+(?:\.[0-9]+)?)\s*(kg|kgs|కిలోలు|కిలో|కేజీ|pcs|ప్యాకెట్లు|ప్యాక్)?', raw, re.I)
        qty = float(qty_match.group(1)) if qty_match else 1
        if qty_match: name = (name[:qty_match.start()] + name[qty_match.end():]).strip(' ,.-')
        name = re.sub(r'^(of|for|a|an|i)\s+', '', name, flags=re.I).strip()
        name = re.sub(r'^(मुझे|मुझको|నాకు)\s*', '', name).strip()
        if not name: return {'ok': False, 'error': 'Please say which product you need to buy.'}
        unit = qty_match.group(2) if qty_match and qty_match.group(2) else ''
        return {'ok': True, 'type': 'RESTOCK', 'amount': qty, 'customer': None, 'product_name': name, 'unit': unit, 'description': raw, 'transcript': raw, 'confidence': 'review'}
    amount = parse_amount(raw)
    if amount is None or amount <= 0:
        return {'ok': False, 'error': 'Could not identify a valid amount. Please include a number, e.g. 500.'}

    # Expenses are store outflows and never alter a customer ledger.
    expense_terms = ['i bought', 'we bought', 'i purchased', 'we purchased', 'expense', 'spent', 'shop rent', 'electricity bill', 'kharcha', 'खर्च', 'व्यయం', 'ఖర్చు', 'కొన్నాను', 'కొనుగోలు చేశాను', 'కొనుగోలు చేసాను', 'खरीदा', 'खरीद लिया']
    if any(x in low for x in expense_terms):
        return {'ok': True, 'type': 'EXPENSE', 'amount': amount, 'customer': None,
                'description': raw, 'transcript': raw, 'confidence': 'high'}

    customers = get_customers()
    # Prefer an exact existing customer match, preventing fragments like "Siri but".
    normalized_raw = norm_text(raw).casefold()
    # Exact Unicode-aware substring matching works for Latin, Devanagari and Telugu names.
    # Do not translate proper names: preserve the spelling/script stored in the khata.
    customer = match_customer(raw, customers)

    # Determine direction from the shopkeeper's point of view.
    # CREDIT = shopkeeper gives value to customer; PAYMENT = shopkeeper receives money.
    payment_patterns = [
        r'\b(?:customer\s+)?(?:paid|pays)\s+(?:me|us)\b',
        r'\b(?:i|we)\s+(?:have\s+)?received\b', r'\breceived\s+(?:from)\b',
        r'\b(?:repaid|returned)\b', r'\bpayment\s+received\b',
        r'\b(?:jama|mil gaya)\b', 'నాకు చెల్లించాడు', 'నాకు చెల్లించింది', 'డబ్బులు ఇచ్చాడు', 'డబ్బులు ఇచ్చింది',
        'నాకు ఇచ్చాడు', 'నాకు ఇచ్చింది', 'చెల్లించాడు', 'చెల్లించింది', 'డబ్బులు కట్టాడు', 'డబ్బులు కట్టింది', 'పేమెంట్ ఇచ్చాడు', 'పేమెంట్ చేసింది', 'మొత్తం చెల్లించాడు', 'చెల్లించారు', 'కట్టింది', 'కట్టాడు',
        r'\b(?:kattindi|kattadu|chellinchindi|chellinchadu|chellinchaaru)\b',
        'मुझे पैसे दिए', 'मुझे भुगतान किया', 'जमा किए', 'ने मुझे.*दिए', 'ने मुझे.*दिया'
    ]
    credit_patterns = [
        r'\b(?:i|we)\s+(?:have\s+)?paid\b', r'\b(?:i|we)\s+gave\b',
        r'\b(?:should|has to|needs to|will)\s+pay\s+(?:me|us)\b',
        r'\b(?:owes?\s+me|due\s+to\s+me)\b', r'\b(?:bought|taken)\b.*\b(?:credit|udhaar|later|pay)\b',
        r'\b(?:add|put)\b.*\b(?:account|khata)\b',
        'నేను.*ఇచ్చాను', 'నేను.*కట్టాను', 'నేను.*చెల్లించాను', 'నాకు.*బాకీ', 'తర్వాత చెల్లించాలి', 'అప్పుగా ఇచ్చాను', 'అరువుగా ఇచ్చాను', 'కొనుక్కొని.*తర్వాత', 'బాకీ పెట్టు', 'ఖాతాలో వేయి',
        r'\b(?:appuga|aruvuga)\s+(?:ichanu|ichchanu|ichcha)\b', r'\b(?:ichanu|ichchanu)\b.*\b(?:appu|udhar)\b',
        'నేను.*చెల్లించాను', 'నా దగ్గర అప్పు', 'ఉధారంగా',
        'मैंने.*दिए', 'मैंने.*दिया', 'मैंने.*भुगतान किया', 'मुझे.*देना है', 'उधार', 'बाद में देगा', 'बाद में देगी'
    ]
    is_payment = any(re.search(p, low) for p in payment_patterns)
    is_credit = any(re.search(p, low) for p in credit_patterns)

    # Explicit subject direction takes precedence over generic word "paid".
    if is_credit and not is_payment:
        kind = 'CREDIT'
    elif is_payment and not is_credit:
        kind = 'PAYMENT'
    elif is_credit and is_payment:
        # Resolve common clauses: "Siri paid me" is payment; "I paid Siri" is credit.
        if re.search(r'\b(?:i|we)\s+(?:have\s+)?paid\b', low): kind = 'CREDIT'
        elif re.search(r'\b(?:paid|pays)\s+(?:me|us)\b', low): kind = 'PAYMENT'
        else:
            return {'ok': False, 'error': 'I am not sure whether money was given or received. Please rephrase.'}
    else:
        # Fallback: "Siri paid 500" means customer paid the shopkeeper.
        if re.search(r'\bpaid\b', low): kind = 'PAYMENT'
        elif re.search(r'\b(?:bought|credit|udhaar|owe|should pay)\b', low): kind = 'CREDIT'
        else:
            return {'ok': False, 'error': 'Could not determine whether this is credit or payment. Say for example: “I paid Siri 500” or “Siri paid me 500”.'}

    if not customer:
        # If customer not in saved khata, extract a likely name only after a clear transaction cue.
        patterns = [r'\b(?:paid|pay|owes?|bought|gave|received from)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)',
                    r'\b([A-Z][a-z]+)\s+(?:should pay|paid me|bought)\b']
        for pat in patterns:
            m = re.search(pat, raw)
            if m:
                candidate = m.group(1).strip()
                if candidate.lower() not in {'me','us','i','we'}:
                    customer = candidate.title(); break
    if not customer:
        return {'ok': False, 'error': 'I could not confidently identify the customer. Use an existing customer name or add the customer first.'}

    return {'ok': True, 'type': kind, 'amount': amount, 'customer': customer,
            'description': raw, 'transcript': raw, 'confidence': 'review'}


@app.get('/api/health')
def health():
    return jsonify({'status': 'ok', 'service': 'BhashaBuddy API'})

@app.get('/api/dashboard')
def dashboard(): return jsonify(dashboard_data())

@app.get('/api/customers')
def customers():
    with connection() as db:
        rows = db.execute('''SELECT c.id,c.name, COALESCE(SUM(CASE WHEN t.type='CREDIT' THEN t.amount WHEN t.type='PAYMENT' THEN -t.amount ELSE 0 END),0) balance FROM customers c LEFT JOIN transactions t ON c.id=t.customer_id GROUP BY c.id ORDER BY c.name''').fetchall()
        return jsonify([dict(r) for r in rows])

@app.get('/api/customers/<int:cid>/transactions')
def customer_transactions(cid):
    with connection() as db:
        rows = db.execute('SELECT * FROM transactions WHERE customer_id=? ORDER BY id DESC', (cid,)).fetchall()
        return jsonify([dict(r) for r in rows])

@app.post('/api/transactions/preview')
def preview():
    body = request.get_json(silent=True) or {}
    return jsonify(parse_transaction(body.get('text', '')))

@app.post('/api/speak')
def speak_text():
    body = request.get_json(silent=True) or {}
    text = (body.get('text') or '').strip()
    language = body.get('language', 'en')
    language_codes = {'en': 'en', 'hi': 'hi', 'te': 'te'}
    if not text or language not in language_codes:
        return jsonify({'error': 'Text and a supported language (en/hi/te) are required.'}), 400
    try:
        from io import BytesIO
        audio = BytesIO()
        gTTS(text=text, lang=language_codes[language], slow=False).write_to_fp(audio)
        audio.seek(0)
        from flask import send_file
        return send_file(audio, mimetype='audio/mpeg', download_name='bhashabuddy.mp3')
    except Exception as exc:
        return jsonify({'error': 'Speech generation failed. Check internet access from the backend: ' + str(exc)}), 503


@app.post('/api/transcribe')
def transcribe():
    """Transcribe recorded audio with Sarvam Saaras v4 auto language detection.
    Local Faster-Whisper remains available when SARVAM_API_KEY is not configured.
    """
    if 'audio' not in request.files:
        return jsonify({'ok': False, 'error': 'No audio file uploaded.'}), 400
    audio = request.files['audio']
    input_path = None
    wav_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix='.webm') as f:
            audio.save(f.name)
            input_path = f.name
        if os.path.getsize(input_path) < 1500:
            return jsonify({'ok': False, 'error': 'The recording is empty or too short. Speak for at least one second, then press Stop.'}), 422

        api_key = os.getenv('SARVAM_API_KEY', '').strip()
        if api_key.lower() in {'put_your_sarvam_api_key_here', 'your_actual_api_key', 'replace_me'}:
            api_key = ''
        transcript = ''
        detected_language = None
        language_probability = None
        provider = 'faster-whisper'

        if api_key:
            # Saaras v4 accepts WebM/Opus and auto-detects among 22 Indian
            # languages plus English. Keep the key on the server, never in React.
            with open(input_path, 'rb') as audio_file:
                response = requests.post(
                    'https://api.sarvam.ai/speech-to-text',
                    headers={'api-subscription-key': api_key},
                    files={'file': (audio.filename or 'voice.webm', audio_file, audio.mimetype or 'audio/webm')},
                    data={'model': 'saaras:v4', 'mode': 'codemix', 'language_code': 'unknown', 'keyterms': json.dumps(get_customers()[:50])},
                    timeout=(15, 90)
                )
            if not response.ok:
                try:
                    detail = response.json().get('error', {}).get('message') or response.json().get('message') or response.text[:300]
                except Exception:
                    detail = response.text[:300]
                app.logger.error('Sarvam STT error %s: %s', response.status_code, detail)
                return jsonify({'ok': False, 'error': f'Speech recognition service error ({response.status_code}): {detail}'}), 502
            payload = response.json()
            transcript = (payload.get('transcript') or '').strip()
            detected_language = payload.get('language_code')
            language_probability = payload.get('language_probability')
            provider = 'sarvam-saaras-v4'
        else:
            # Offline/local fallback. It is less reliable for Indian language
            # accents than Saaras v4, but keeps the app usable without an API key.
            with tempfile.NamedTemporaryFile(delete=False, suffix='.wav') as f:
                wav_path = f.name
            conversion = subprocess.run(
                ['ffmpeg', '-y', '-i', input_path, '-vn', '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le', wav_path],
                capture_output=True, text=True, timeout=45
            )
            if conversion.returncode != 0 or not os.path.exists(wav_path) or os.path.getsize(wav_path) < 1000:
                return jsonify({'ok': False, 'error': 'Could not decode the microphone recording. Please try again.'}), 422
            segments, info = whisper_model().transcribe(
                wav_path, language=None, task='transcribe', beam_size=5, best_of=5,
                temperature=0.0, vad_filter=False, condition_on_previous_text=False,
                compression_ratio_threshold=2.4, log_prob_threshold=-1.0, no_speech_threshold=0.6,
                initial_prompt='Indian shopkeeper conversation in Telugu, Hindi and English. Names: Siri, Ramesh. Telugu: బాకీ, అప్పు, చెల్లింపు, కొనాలి, ఖర్చు. Hindi: उधार, बकाया, भुगतान, खरीदना, खर्च.'
            )
            transcript = ' '.join(segment.text.strip() for segment in segments).strip()
            detected_language = getattr(info, 'language', None)
            language_probability = getattr(info, 'language_probability', None)

        if not transcript:
            return jsonify({'ok': False, 'error': 'No clear speech was detected. Check your microphone, record for 2–10 seconds, and press Stop.'}), 422

        qlow = transcript.casefold()
        query_words = ['balance','outstanding','how much','owe','बकाया','बैलेंस','कितना','कितने','బ్యాలెన్స్','బాకీ','ఎంత','ఎన్ని']
        if any(word in qlow for word in query_words):
            result = {'ok': True, 'type': 'QUERY', 'query_text': transcript, 'transcript': transcript}
        else:
            result = parse_transaction(transcript)
        result['transcript'] = transcript
        result['language_detected'] = detected_language
        result['language_probability'] = round(float(language_probability), 3) if language_probability is not None else None
        result['speech_provider'] = provider
        if not result.get('ok'):
            result['error'] += f" (Detected language: {detected_language or 'unknown'})"
        return jsonify(result)

    except requests.Timeout:
        return jsonify({'ok': False, 'error': 'Speech recognition timed out. Check your internet connection and try a shorter recording.'}), 504
    except requests.RequestException as exc:
        app.logger.exception('Speech recognition network error')
        return jsonify({'ok': False, 'error': 'Could not reach the speech recognition service. Check the backend internet connection.'}), 502
    except subprocess.TimeoutExpired:
        return jsonify({'ok': False, 'error': 'Audio conversion took too long. Please try a shorter recording.'}), 422
    except Exception as exc:
        app.logger.exception('Audio transcription failed')
        return jsonify({'ok': False, 'error': 'Transcription failed: ' + str(exc)}), 500
    finally:
        for path in (input_path, wav_path):
            if path and os.path.exists(path):
                try: os.remove(path)
                except OSError: pass


@app.post('/api/transactions/confirm')
def confirm():
    body = request.get_json(silent=True) or {}
    kind = body.get('type'); customer = (body.get('customer') or '').strip(); description = body.get('description', '')
    try:
        amount = float(body.get('amount'))
        if amount <= 0: raise ValueError()
    except (TypeError, ValueError): return jsonify({'error': 'Amount must be greater than zero.'}), 400
    if kind == 'RESTOCK':
        product=(body.get('product_name') or '').strip()
        if not product: return jsonify({'error':'Product name is required.'}),400
        with connection() as db: db.execute('INSERT INTO restock_items(product_name,quantity,unit,status) VALUES(?,?,?,?)',(product,amount,body.get('unit',''),'PENDING'))
        return jsonify({'success':True,'message':'Added to purchase list.'})
    if kind not in {'CREDIT','PAYMENT','EXPENSE'}: return jsonify({'error': 'Invalid transaction type.'}), 400
    if kind != 'EXPENSE' and not customer: return jsonify({'error': 'Customer name is required.'}), 400
    with connection() as db:
        cid = None
        if kind != 'EXPENSE':
            existing = db.execute('SELECT id FROM customers WHERE name=? COLLATE NOCASE', (customer,)).fetchone()
            if not existing:
                # A new account is created only after the shopkeeper explicitly confirms the preview.
                db.execute('INSERT INTO customers(name) VALUES (?)', (customer,))
                existing = db.execute('SELECT id FROM customers WHERE name=? COLLATE NOCASE', (customer,)).fetchone()
            cid = existing['id']
        db.execute('INSERT INTO transactions(customer_id,amount,type,description) VALUES (?,?,?,?)', (cid, amount, kind, description))
        balance = None
        if cid:
            balance = db.execute("SELECT COALESCE(SUM(CASE WHEN type='CREDIT' THEN amount WHEN type='PAYMENT' THEN -amount ELSE 0 END),0) b FROM transactions WHERE customer_id=?", (cid,)).fetchone()['b']
    return jsonify({'success': True, 'message': 'Transaction saved.', 'customer_balance': balance})

@app.get('/api/query')
def query():
    q=request.args.get('q',''); lang=request.args.get('lang','en')
    with connection() as db:
        rows=db.execute("SELECT c.id,c.name, COALESCE(SUM(CASE WHEN t.type='CREDIT' THEN t.amount WHEN t.type='PAYMENT' THEN -t.amount ELSE 0 END),0) balance FROM customers c LEFT JOIN transactions t ON c.id=t.customer_id GROUP BY c.id").fetchall()
    match=match_customer(q,rows)
    if match:
        amount=f"₹{match['balance']:,.0f}"; answers={'en':f"{match['name']} owes {amount}.",'hi':f"{match['name']} पर {amount} बकाया है।",'te':f"{match['name']} {amount} బాకీ ఉన్నారు."}; a=answers.get(lang,answers['en'])
        return jsonify({'answer':a,'spoken_answer':a,'balance':match['balance'],'customer':match['name']})
    if any(w in q.lower() for w in ['total','overall','sab','कुल','మొత్తం']):
        total=sum(r['balance'] for r in rows); amount=f"₹{total:,.0f}"; answers={'en':f'Total outstanding is {amount}.','hi':f'कुल बकाया {amount} है।','te':f'మొత్తం బాకీ {amount}.'}; a=answers.get(lang,answers['en'])
        return jsonify({'answer':a,'spoken_answer':a,'balance':total})
    answers={'en':"I couldn't identify the customer. Check the saved customer name or add the customer first.",'hi':'ग्राहक की पहचान नहीं हो पाई। ग्राहक का नाम जाँचें या पहले ग्राहक जोड़ें।','te':'వినియోగదారుని గుర్తించలేకపోయాను. సేవ్ చేసిన పేరును తనిఖీ చేయండి లేదా ముందుగా చేర్చండి.'}; a=answers.get(lang,answers['en'])
    return jsonify({'answer':a,'spoken_answer':a})

@app.get('/api/transactions')
def all_transactions():
    with connection() as db:
        rows=db.execute("SELECT t.id,t.amount,t.type,t.description,t.created_at,c.name customer FROM transactions t LEFT JOIN customers c ON c.id=t.customer_id ORDER BY t.id DESC LIMIT 300").fetchall()
        return jsonify([dict(r) for r in rows])

@app.get('/api/shop')
def get_shop():
    with connection() as db: return jsonify(dict(db.execute('SELECT * FROM shop_profile WHERE id=1').fetchone()))

@app.put('/api/shop')
def update_shop():
    b=request.get_json(silent=True) or {}
    with connection() as db: db.execute('UPDATE shop_profile SET shop_name=?,owner_name=?,phone=?,address=?,business_type=?,notes=? WHERE id=1',(b.get('shop_name','Sharma General Store'),b.get('owner_name',''),b.get('phone',''),b.get('address',''),b.get('business_type','Kirana / Grocery'),b.get('notes','')))
    return jsonify({'success':True})

@app.get('/api/inventory')
def inventory():
    with connection() as db:
        products=[dict(r) for r in db.execute('SELECT * FROM products ORDER BY name').fetchall()]
        restock=[dict(r) for r in db.execute("SELECT * FROM restock_items WHERE status='PENDING' ORDER BY id DESC").fetchall()]
    return jsonify({'products':products,'restock':restock})

@app.post('/api/inventory/products')
def save_product():
    b=request.get_json(silent=True) or {}; name=(b.get('name') or '').strip()
    if not name: return jsonify({'error':'Product name is required.'}),400
    try: qty=float(b.get('quantity',0)); minimum=float(b.get('min_stock',0)); pp=float(b.get('purchase_price',0)); sp=float(b.get('selling_price',0))
    except (TypeError,ValueError): return jsonify({'error':'Quantity and prices must be numbers.'}),400
    with connection() as db: db.execute('''INSERT INTO products(name,quantity,unit,purchase_price,selling_price,min_stock,updated_at) VALUES(?,?,?,?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(name) DO UPDATE SET quantity=excluded.quantity,unit=excluded.unit,purchase_price=excluded.purchase_price,selling_price=excluded.selling_price,min_stock=excluded.min_stock,updated_at=CURRENT_TIMESTAMP''',(name,qty,b.get('unit','kg'),pp,sp,minimum))
    return jsonify({'success':True})

@app.post('/api/inventory/restock')
def add_restock():
    b=request.get_json(silent=True) or {}; name=(b.get('product_name') or '').strip()
    if not name: return jsonify({'error':'Product name is required.'}),400
    try: qty=float(b.get('quantity',1))
    except (TypeError,ValueError): return jsonify({'error':'Quantity must be numeric.'}),400
    with connection() as db: db.execute('INSERT INTO restock_items(product_name,quantity,unit,status) VALUES(?,?,?,?)',(name,qty,b.get('unit',''),'PENDING'))
    return jsonify({'success':True})

@app.patch('/api/inventory/restock/<int:item_id>')
def complete_restock(item_id):
    body=request.get_json(silent=True) or {}
    try: paid=float(body.get('paid_amount',0) or 0)
    except (TypeError,ValueError): return jsonify({'error':'Purchase amount must be numeric.'}),400
    if paid < 0: return jsonify({'error':'Purchase amount cannot be negative.'}),400
    with connection() as db:
        item=db.execute('SELECT * FROM restock_items WHERE id=?',(item_id,)).fetchone()
        if not item: return jsonify({'error':'Restock item not found.'}),404
        if item['status']=='DONE': return jsonify({'error':'This purchase was already confirmed.'}),409
        product=db.execute('SELECT id,quantity,unit FROM products WHERE name=? COLLATE NOCASE',(item['product_name'],)).fetchone()
        if product: db.execute('UPDATE products SET quantity=quantity+?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(item['quantity'],product['id']))
        else: db.execute('INSERT INTO products(name,quantity,unit,min_stock) VALUES(?,?,?,0)',(item['product_name'],item['quantity'],item['unit'] or 'unit'))
        db.execute("UPDATE restock_items SET status='DONE' WHERE id=?",(item_id,))
        if paid > 0:
            db.execute('INSERT INTO transactions(customer_id,amount,type,description) VALUES(NULL,?,?,?)',(paid,'EXPENSE',f"Inventory purchase: {item['product_name']} ({item['quantity']} {item['unit'] or ''})"))
    return jsonify({'success':True,'message':'Purchase confirmed; stock and expense updated.'})

@app.delete('/api/inventory/products/<int:pid>')
def delete_product(pid):
    with connection() as db: db.execute('DELETE FROM products WHERE id=?',(pid,))
    return jsonify({'success':True})

if __name__ == '__main__':
    init_db(); app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
