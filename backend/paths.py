import os

BACKEND_DIR  = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BACKEND_DIR)

FRONTEND_DIR = os.path.join(PROJECT_ROOT, 'frontend')
DATA_DIR     = os.path.join(PROJECT_ROOT, 'data')
CSV_DIR      = os.path.join(DATA_DIR, 'csv')
PDF_DIR      = os.path.join(PROJECT_ROOT, 'data', 'pdfs')
DB_DIR       = os.path.join(DATA_DIR, 'db')
UPLOADS_DIR  = os.path.join(PROJECT_ROOT, 'uploads')

DB_PATH = os.path.join(DB_DIR, 'satyam_erp.db')
