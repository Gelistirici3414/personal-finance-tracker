# Manual "Yenile" runs on a background thread (services/refresh_jobs.py) so a
# web request never blocks for the 20–60s scrape. The scheduler worker still
# runs its own periodic scrape. Timeout is 90s to comfortably cover the slowest
# single request (file uploads, CSV export); background refresh is unaffected.
web: gunicorn wsgi:app -w 2 -b 0.0.0.0:$PORT --timeout 90 --graceful-timeout 30
worker: python run_scheduler.py
