"""Discounts & market deals — unified page serving REAL, live-scraped
offers for BİM, A101, ŞOK and Migros weekly catalogues.

Endpoints:
    GET  /discounts                    → HTML list with filters (market, search)
    GET  /api/discounts                → JSON list of recent deals
    POST /api/discounts/refresh        → start a *background* scrape, returns
                                         202 (started) or 409 (already running)
    GET  /api/discounts/refresh/status → poll the background job state

The manual refresh runs on a daemon thread (services.refresh_jobs) so the
web request — and therefore the Gunicorn worker — never blocks for the
20–60s scrape.  Clients poll the status endpoint until the job reaches a
terminal state (ok / unavailable / error).  The periodic background scrape
still runs in run_scheduler.py; this module queries PromoDeal from the
database and shows ONLY real scraped data.  When no recent data is
available the page shows an honest "Anlık indirim verisi alınamadı"
warning — never fake/mock products.
"""
from flask import Blueprint, render_template, request, jsonify, session
from services.scrapers import (get_recent_deals, CATALOG_URLS,
                               get_last_scraped_per_market)
from services.scheduler import is_running
from services import refresh_jobs

discounts_bp = Blueprint('discounts', __name__)

# Bounds for the "recent deals" window so a malformed ?hours param can't
# produce a 500 or an absurd query.
_MIN_HOURS = 1
_MAX_HOURS = 24 * 30  # 30 days


def _safe_int(value, default, lo=0, hi=None):
    """Parse an int query param defensively; clamp to [lo, hi] when given."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    if lo is not None and v < lo:
        return lo
    if hi is not None and v > hi:
        return hi
    return v


@discounts_bp.route('/discounts')
def discounts():
    market = request.args.get('market')
    search = request.args.get('search', '').strip().lower()
    hours = _safe_int(request.args.get('hours', 168), 168, _MIN_HOURS, _MAX_HOURS)

    # Validate the market filter against the configured catalog keys so an
    # unknown value (typo / stale link) is treated as "no filter" instead of
    # silently returning nothing.
    if market and market.upper() not in CATALOG_URLS:
        market = None

    # Real scraped data only — mock offers are intentionally NOT injected.
    deals = get_recent_deals(market=market, hours=hours, limit=500)
    if search:
        deals = [d for d in deals
                 if search in (d.product or '').lower()
                 or search in (getattr(d, 'market', '') or '').lower()
                 or search in (getattr(d, 'ocr_text', '') or '').lower()]

    markets = list(CATALOG_URLS.keys())
    last_scraped = get_last_scraped_per_market()
    return render_template('discounts.html', deals=deals, markets=markets,
                           active_market=(market or '').upper(), search=search,
                           is_scraping=is_running(),
                           last_scraped=last_scraped,
                           hours=hours)



def _deal_to_dict(d):
    """Normalise a PromoDeal ORM row into a JSON-safe shape."""
    scraped = getattr(d, 'scraped_at', None)
    return {'id': getattr(d, 'id', None),
            'market': getattr(d, 'market', '') or '',
            'product': getattr(d, 'product', '') or '',
            'price': getattr(d, 'price', None),
            'discount_pct': getattr(d, 'discount_pct', None),
            'image_url': getattr(d, 'image_url', None),
            'scraped_at': scraped.isoformat() if scraped else None}


@discounts_bp.route('/api/discounts', methods=['GET'])
def api_discounts():
    if not session.get('user_id'):
        return jsonify(error='authentication required'), 401
    market = request.args.get('market')
    search = request.args.get('search', '').strip().lower()
    hours = _safe_int(request.args.get('hours', 168), 168, _MIN_HOURS, _MAX_HOURS)
    if market and market.upper() not in CATALOG_URLS:
        market = None

    # Real data only — an empty catalogue returns an empty JSON list.
    deals = get_recent_deals(market=market, hours=hours, limit=500)
    if search:
        deals = [d for d in deals
                 if search in (getattr(d, 'product', '') or '').lower()
                 or search in (getattr(d, 'market', '') or '').lower()]

    return jsonify([_deal_to_dict(d) for d in deals])


@discounts_bp.route('/api/discounts/refresh', methods=['POST'])
def api_refresh():
    """Start a *background* scrape and return immediately.

    Response codes:
        202  job started (or already running) — poll /refresh/status
        401  not logged in
    The 20-second+ scrape no longer happens inside this request, so a
    Gunicorn/Render worker timeout can never kill it mid-flight.
    """
    if not session.get('user_id'):
        return jsonify(error='authentication required'), 401

    snap = refresh_jobs.start()
    if snap['status'] == 'running':
        return jsonify(
            status='running',
            job=refresh_jobs.status(),
            message='Yenileme arka planda başladı (20–60 sn sürebilir).',
        ), 202
    # A job was not started because a previous run already reached a
    # terminal state and the client is re-polling; surface that result.
    return jsonify(status=snap['status'], job=refresh_jobs.status()), 200


@discounts_bp.route('/api/discounts/refresh/status', methods=['GET'])
def api_refresh_status():
    """Lightweight poll endpoint for the background refresh job.

    Returns the current job state: {status, started_at, finished_at,
    scraped, total, message, error, markets}.  status is one of
    idle | running | ok | unavailable | error.
    """
    if not session.get('user_id'):
        return jsonify(error='authentication required'), 401
    return jsonify(refresh_jobs.status()), 200



