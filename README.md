# TEOP Cleaner

A web app that removes teacher-edition answer overlays (TEOP separation ink) from PDF workbooks — cleanly, without covering any question text.

## How it works

Teacher edition PDFs use a special **TEOP (Teacher Edition Overprint)** separation ink to print answers in red. This app detects that ink layer in the PDF content streams and removes only those operations, leaving all question text, diagrams, and formatting completely intact.

## Usage

1. Drag & drop (or browse) a teacher edition PDF
2. Watch the progress bar as pages are processed
3. The cleaned student PDF downloads automatically

## Run locally

```bash
pip install -r requirements.txt
python app.py
```

Then open http://localhost:5050

## Deploy

This app is ready to deploy on [Render](https://render.com):

1. Push this repo to GitHub
2. Go to [render.com](https://render.com) → New → Web Service
3. Connect your GitHub repo
4. Render auto-detects the `Procfile` — just click **Deploy**
