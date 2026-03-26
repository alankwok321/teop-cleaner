import io
import re
import time
import uuid
import threading
from flask import Flask, request, jsonify, render_template, send_file, abort
import pikepdf

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024  # 100 MB limit

# In-memory job store
jobs = {}
jobs_lock = threading.Lock()


# ── PDF processing logic ──────────────────────────────────────────────────────

def find_teop_cs_name(page):
    """Return the set of color-space resource names that map to TEOP separation."""
    res = page.get('/Resources', {})
    cs_dict = res.get('/ColorSpace', {})
    teop_names = set()
    for cs_name, cs_val in cs_dict.items():
        if isinstance(cs_val, pikepdf.Array) and len(cs_val) >= 2:
            if str(cs_val[0]) == '/Separation' and str(cs_val[1]) == '/TEOP':
                teop_names.add(str(cs_name))
    return teop_names


def strip_teop(data: bytes, teop_cs_names: set):
    """
    Parse a PDF content stream and remove all operations that use a TEOP
    (Teacher Edition Overprint) separation color space.

    Returns (new_bytes, elements_removed).
    """
    if not teop_cs_names:
        return data, 0

    text = data.decode('latin-1')
    lines = text.split('\n')
    output = []
    current_nonstroke_cs = None
    removed = 0
    i = 0

    while i < len(lines):
        line = lines[i]
        s = line.strip()

        # ── Non-stroking CS setting (/CSX cs  or  /CSX cs VALUE scn) ────────
        m = re.match(r'^(/\w+)\s+cs\b', s)
        if m:
            cs_name = m.group(1)
            current_nonstroke_cs = cs_name
            if cs_name in teop_cs_names:
                removed += 1
                i += 1
                continue

        # ── Standalone scn value line ─────────────────────────────────────
        if re.match(r'^[\d\. ]+scn$', s):
            if current_nonstroke_cs in teop_cs_names:
                i += 1
                continue

        # ── Stroking TEOP CS lines (red underlines / strokes) ─────────────
        ms = re.match(r'^(/\w+)\s+CS\b', s)
        if ms and ms.group(1) in teop_cs_names:
            i += 1
            continue
        if re.match(r'^[\d\. ]+SCN$', s) and current_nonstroke_cs in teop_cs_names:
            i += 1
            continue

        # ── Device color resets the non-stroking CS ───────────────────────
        if (re.match(r'^[\d\. ]+k$', s) or
                re.match(r'^[\d\. ]+g$', s) or
                re.match(r'^[\d\. ]+rg$', s)):
            current_nonstroke_cs = None

        # ── BT … ET text block ────────────────────────────────────────────
        if s == 'BT':
            block = [line]
            j = i + 1
            block_cs = current_nonstroke_cs   # inherit outer color state
            while j < len(lines) and lines[j].strip() != 'ET':
                bl = lines[j].strip()
                m2 = re.match(r'^(/\w+)\s+cs\b', bl)
                if m2:
                    block_cs = m2.group(1)
                block.append(lines[j])
                j += 1
            if j < len(lines):
                block.append(lines[j])        # the ET line

            if block_cs in teop_cs_names:
                # Count text spans removed (Tj / TJ operators inside the block)
                spans = sum(1 for l in block if re.search(r'\bTJ\b|\bTj\b', l))
                removed += max(spans, 1)
                current_nonstroke_cs = block_cs   # CS state persists after ET
                i = j + 1
                continue
            else:
                output.extend(block)
                i = j + 1
                continue

        # ── Answer box outlines are plain CMYK black — keep them ─────────
        output.append(line)
        i += 1

    return '\n'.join(output).encode('latin-1'), removed


def process_pdf(input_bytes: bytes, progress_cb=None):
    """
    Open the PDF, strip all TEOP answer ink, and return
    (output_bytes, pages_modified, total_elements_removed).
    """
    pages_modified = 0
    total_removed = 0

    with pikepdf.open(io.BytesIO(input_bytes)) as pdf:
        total_pages = len(pdf.pages)
        for idx, page in enumerate(pdf.pages):
            teop_names = find_teop_cs_name(page)
            if teop_names:
                contents = page['/Contents']
                streams = (list(contents)
                           if isinstance(contents, pikepdf.Array)
                           else [contents])
                for stream_obj in streams:
                    orig = stream_obj.read_bytes()
                    new, removed = strip_teop(orig, teop_names)
                    if new != orig:
                        pages_modified += 1
                        total_removed += removed
                        stream_obj.write(new)

            if progress_cb:
                progress_cb(int((idx + 1) / total_pages * 90))

        out_buf = io.BytesIO()
        pdf.save(out_buf)

    if progress_cb:
        progress_cb(100)

    out_buf.seek(0)
    return out_buf.read(), pages_modified, total_removed


# ── Background job runner ─────────────────────────────────────────────────────

def run_job(job_id: str, input_bytes: bytes):
    def progress_cb(pct):
        with jobs_lock:
            if job_id in jobs:
                jobs[job_id]['progress'] = pct

    try:
        with jobs_lock:
            jobs[job_id]['status'] = 'processing'

        output_bytes, pages_modified, elements_removed = process_pdf(
            input_bytes, progress_cb=progress_cb
        )

        with jobs_lock:
            jobs[job_id].update({
                'status': 'done',
                'progress': 100,
                'result_bytes': output_bytes,
                'pages_modified': pages_modified,
                'elements_removed': elements_removed,
            })
    except Exception as exc:
        with jobs_lock:
            jobs[job_id].update({
                'status': 'error',
                'error': str(exc),
            })


# ── Cleanup thread (removes jobs older than 10 minutes) ──────────────────────

def cleanup_loop():
    while True:
        time.sleep(60)
        cutoff = time.time() - 600
        with jobs_lock:
            stale = [jid for jid, j in jobs.items() if j['created_at'] < cutoff]
            for jid in stale:
                del jobs[jid]

threading.Thread(target=cleanup_loop, daemon=True).start()


# ── Flask routes ──────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return render_template('index.html')


@app.route('/upload', methods=['POST'])
def upload():
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    f = request.files['file']
    if not f.filename or not f.filename.lower().endswith('.pdf'):
        return jsonify({'error': 'Please upload a PDF file'}), 400

    input_bytes = f.read()
    if len(input_bytes) == 0:
        return jsonify({'error': 'Uploaded file is empty'}), 400

    # Derive a clean output filename
    stem = f.filename[:-4] if f.filename.lower().endswith('.pdf') else f.filename
    output_filename = stem + '_student.pdf'

    job_id = str(uuid.uuid4())
    with jobs_lock:
        jobs[job_id] = {
            'status': 'pending',
            'progress': 0,
            'pages_modified': None,
            'elements_removed': None,
            'result_bytes': None,
            'original_filename': output_filename,
            'error': None,
            'created_at': time.time(),
        }

    t = threading.Thread(target=run_job, args=(job_id, input_bytes), daemon=True)
    t.start()

    return jsonify({'job_id': job_id}), 202


@app.route('/status/<job_id>')
def status(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    return jsonify({
        'status': job['status'],
        'progress': job['progress'],
        'pages_modified': job['pages_modified'],
        'elements_removed': job['elements_removed'],
        'error': job['error'],
    })


@app.route('/download/<job_id>')
def download(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
    if job is None or job['status'] != 'done':
        abort(404)
    return send_file(
        io.BytesIO(job['result_bytes']),
        mimetype='application/pdf',
        as_attachment=True,
        download_name=job['original_filename'],
    )


if __name__ == '__main__':
    app.run(debug=True, port=5050)
