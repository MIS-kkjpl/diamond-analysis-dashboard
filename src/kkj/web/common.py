"""
Shared pieces of the web app: database engine, templates and their filters, the signed-in
user's name (see web/auth.py), and the live status shown on every page.
"""
import json
import math
import re
import threading
import time
from functools import lru_cache
from pathlib import Path

import pandas as pd
from fastapi import Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import text

from kkj import settings
from kkj.viz import indian, money, pct

HERE = Path(__file__).resolve().parent


@lru_cache
def engine():
    """dashboard_app: reads every schema, writes only brain and config."""
    return settings.app_engine()


def read(sql, **params):
    """A query as a DataFrame. Text columns hold None for missing values: pandas' string type uses NaN, which
    templates would print as 'nan'."""
    with engine().connect() as conn:
        df = pd.read_sql(text(sql), conn, params=params)
    for col in df.columns:
        if pd.api.types.is_string_dtype(df[col]) and not pd.api.types.is_object_dtype(df[col]):
            df[col] = df[col].astype(object).where(df[col].notna(), None)
    return df


_CACHE = {}
_REFRESHING = set()
_LOCK = threading.Lock()


def _load(key, fn, args):
    with engine().connect() as conn:
        value = fn(conn, *args)
    _CACHE[key] = (time.time(), value)
    return value


def _refresh_in_background(key, fn, args):
    with _LOCK:
        if key in _REFRESHING:
            return
        _REFRESHING.add(key)

    def run():
        try:
            _load(key, fn, args)
        except Exception:                      # keep serving the old value; the next request tries again
            pass
        finally:
            _REFRESHING.discard(key)
    threading.Thread(target=run, daemon=True).start()


def cached(fn, *args, ttl=600, stale_ok=False):
    """fn(conn, *args) from kkj.db.queries, kept for ttl seconds (heavy reads shared by many requests).
    stale_ok: once older than ttl, keep returning the old value while a background thread reloads it, so no
    request waits for a slow load except the very first."""
    key = (fn.__name__, args)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    if hit and stale_ok:
        _refresh_in_background(key, fn, args)
        return hit[1]
    return _load(key, fn, args)


def warm(fn, *args):
    """Load fn(conn, *args) into the cache in the background (at start-up), unless already there."""
    if (fn.__name__, args) not in _CACHE:
        _refresh_in_background((fn.__name__, args), fn, args)


def clear_cache():
    _CACHE.clear()


def who(request: Request):
    """The signed-in person's display name, recorded with approvals, notes and settings changes."""
    user = getattr(request.state, "user", None)
    return user["display_name"] if user else ""


def _date(value, fmt="%d %b %Y"):
    if value is None or (isinstance(value, float) and math.isnan(value)) or pd.isna(value):
        return "–"
    return pd.Timestamp(value).strftime(fmt)


def _ago(value):
    if value is None or pd.isna(value):
        return "–"
    delta = pd.Timestamp.now(tz="Asia/Kolkata").tz_localize(None) - pd.Timestamp(value)
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 24 * 60:
        return f"{minutes // 60} h ago"
    return f"{delta.days} d ago"


def _num(value, decimals=0):
    if value is None or (isinstance(value, float) and (math.isnan(value) or math.isinf(value))):
        return "–"
    return indian(float(value), decimals)


def flatten(value, prefix=""):
    """{'receiver': {'pcs': 15}} -> [('receiver · pcs', 15)] for evidence tables."""
    if isinstance(value, str):
        value = json.loads(value or "{}")
    rows = []
    for key, v in (value or {}).items():
        label = f"{prefix}{str(key).replace('_', ' ')}"
        if isinstance(v, dict):
            rows += flatten(v, f"{label} · ")
        elif isinstance(v, float):
            rows.append((label, "–" if not math.isfinite(v) else f"{v:,.2f}".rstrip("0").rstrip(".")))
        elif isinstance(v, list):
            rows.append((label, ", ".join(map(str, v))))
        else:
            rows.append((label, "–" if v is None else v))
    return rows


templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters.update(money=money, pct=pct, num=_num, date=_date, ago=_ago,
                             short=lambda b: str(b).split(" / ")[0] if b else "All branches")
# readable names for coded options in Settings (the stored value stays the code)
CHOICE_LABELS = {"item_class_group": "item group", "item_name": "product", "category": "variety (category)",
                 "sub_category": "type (sub-category)", "price_band": "price band", "ct_band": "diamond weight band",
                 "karat": "purity (karat)", "supplier": "supplier", "purity": "purity", "weight_band": "weight range",
                 "diamond_ct": "total diamond weight (carats)", "gross_wt": "gross weight (grams)",
                 "oldest": "oldest pieces first", "lowest_value": "lowest value first", "highest_value": "highest value first"}
def asset_version():
    """Changes whenever app.js / app.css change, so browsers fetch the new copy instead of a saved one."""
    return int(max((HERE / "static" / f).stat().st_mtime for f in ("app.js", "app.css")))


templates.env.globals.update(asset_version=asset_version)


_MD = None


def markdown(value):
    """Markdown from the AI features as HTML. Raw HTML in the text is shown as text, never run (html=False)."""
    global _MD
    if _MD is None:
        from markdown_it import MarkdownIt
        _MD = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable("table")
    from markupsafe import Markup
    # "Recommendation #12" and "#12" become links to the recommendation
    value = re.sub(r"(?<![\w/\[&#])#(\d{1,6})\b", r"[#\1](/recommendations/\1)", value or "")
    return Markup(_MD.render(value))


def brief_line(body):
    """The brief's one-line summary: the first line of text under its first heading."""
    lines = [l.strip() for l in (body or "").splitlines()]
    headed = any(l.startswith("#") for l in lines)
    after_heading = False
    for line in lines:
        if line.startswith("#"):
            after_heading = True
            continue
        if line and (after_heading or not headed):
            return re.sub(r"[*_`]", "", line)[:300]
    return ""


def _feature(key):
    from kkj import features
    return features.on(key)


def _ai_text(kind):
    """The latest AI text of a kind ('season', 'brief') as a dict, or None."""
    from kkj.ai import brief
    df = brief.latest(kind, 1)
    return df.iloc[0].to_dict() if len(df) else None


def _ai_review():
    """(when, notes) of the latest AI second look at the recommendations."""
    from kkj.ai import review
    return review.latest()


templates.env.filters.update(md=markdown, brief_line=brief_line)
def _ai_briefs(n=12):
    """The latest weekly briefs, newest first, as dicts."""
    from kkj.ai import brief
    return brief.latest("brief", n).to_dict("records")


templates.env.globals.update(ai_text=_ai_text, ai_review=_ai_review, ai_briefs=_ai_briefs)
templates.env.globals.update(feature=_feature)


def _can(request, minimum):
    from kkj.web import roles
    return roles.can(request, minimum)


def _role_of(request):
    from kkj.web import roles
    user = getattr(request.state, "user", None) if request is not None else None
    return roles.LABELS.get(user.get("role"), "") if user else ""


templates.env.globals.update(can=_can, role_of=_role_of)
templates.env.globals.update(flatten=flatten, choice_label=lambda c: CHOICE_LABELS.get(str(c), str(c)))


def status():
    """The latest successful recommendation refresh (shown live on every page)."""
    run = read("""SELECT run_id, finished_at AT TIME ZONE 'Asia/Kolkata' AS finished, stock_as_of, sales_to,
                         created, resolved FROM brain.run_log WHERE status = 'success' ORDER BY run_id DESC LIMIT 1""")
    return run.iloc[0].to_dict() if len(run) else None


def data_notice():
    """The data notice shown on every page, if one is set (kkj.notice)."""
    from kkj import notice
    with engine().connect() as conn:
        value = notice.get(conn)
    return value.get("text") if isinstance(value, dict) else None


def render(request: Request, template, active, **context):
    return templates.TemplateResponse(request, template, {
        "who": who(request), "active": active, "status": status(), "notice": data_notice(),
        **context})
