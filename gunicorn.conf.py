import os


bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
workers = max(1, int(os.environ.get('WEB_CONCURRENCY', '2')))
timeout = max(30, int(os.environ.get('GUNICORN_TIMEOUT', '60')))
accesslog = '-'
errorlog = '-'
capture_output = True
