import os

bind = f"0.0.0.0:{os.environ.get('PORT', '7860')}"
workers = 1
threads = int(os.environ.get('GUNICORN_THREADS', '8'))
timeout = int(os.environ.get('GUNICORN_TIMEOUT', '1800'))
keepalive = 5
worker_class = 'gthread'
max_requests = 200
max_requests_jitter = 25
